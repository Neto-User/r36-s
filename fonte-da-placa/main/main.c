/* Transmissor sem fio do R36S.
 *
 * O R36S manda pela serial USB o nome e a senha do Wi-Fi e o estado dos botoes.
 * Este programa acha o receptor.py na rede e repassa o estado por UDP. Nada fica
 * gravado aqui: a senha so vive na memoria enquanto a placa esta ligada.
 *
 * Serial, nos dois sentidos, a 115200:
 *   A5 5A tipo tamanho dados... crc16 (tipo, tamanho e dados entram no CRC)
 *   recebe 'W' nome 0 senha 0 | 'E' estado de 6 bytes
 *   envia  'S' situacao, ping em decimos de ms (2 bytes), IP do PC (4 bytes)
 *          'D' motivo da ultima partida, motivo da ultima queda do Wi-Fi,
 *              quadros bons recebidos (2 bytes)
 */
#include <errno.h>
#include <fcntl.h>
#include <string.h>
#include "driver/uart.h"
#include "esp_crt_bundle.h"
#include "esp_event.h"
#include "esp_https_ota.h"
#include "esp_netif.h"
#include "esp_ota_ops.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "lwip/sockets.h"
#include "nvs_flash.h"
#include "sdkconfig.h"
#if CONFIG_R36S_EMULADOR
#include "esp_eth.h"
#endif

#define VERSAO 2  /* igual a do arquivo placa.versao; aumentar a cada programa novo */
#define SERIAL UART_NUM_0
#define PORTA 36036
#define REPETE_US 10000        /* repete o estado, para cobrir pacotes perdidos */
#define SERIAL_MUDA_US 300000  /* sem noticias do R36S: para de transmitir */
#define PC_MUDO_US 2000000

enum { SEM_SENHA, LIGANDO, PROCURANDO, CONECTADO };

static volatile bool tem_ip;
static bool tem_senha;
static esp_netif_t *placa;
static int sock = -1;
static struct sockaddr_in pc;
static bool tem_pc;
static uint8_t estado[6];
static bool mudou;
static int64_t ouviu_r36s = -SERIAL_MUDA_US, ouviu_pc, enviou;
static uint32_t sessao, seq;
static uint16_t ping;
static int64_t horas[256];
static volatile uint8_t queda_wifi;
static uint16_t quadros;
static volatile uint8_t quedas;
static uint8_t pausas_serial;
static int8_t sinal;

/* Atualizacao pela rede: 0 nada, 1 baixando, 2 falhou */
static volatile uint8_t atualizando;

/* O PC so avisa que ha programa novo. O endereco e fixo, aqui dentro, e a conexao confere
 * o certificado: ninguem na rede consegue mandar a placa instalar outra coisa. */
static void atualiza(void *arg)
{
    esp_http_client_config_t http = {
        .url = CONFIG_R36S_ENDERECO,
        .crt_bundle_attach = esp_crt_bundle_attach,
        .timeout_ms = 10000,
        .keep_alive_enable = true,
    };
    esp_https_ota_config_t cfg = {.http_config = &http};
    if (esp_https_ota(&cfg) == ESP_OK) {
        esp_restart();
    }
    atualizando = 2;
    vTaskDelete(NULL);
}

static uint16_t crc16(const uint8_t *d, size_t n)
{
    uint16_t r = 0xFFFF;
    while (n--) {
        r ^= *d++ << 8;
        for (int i = 0; i < 8; i++) {
            r = r & 0x8000 ? r << 1 ^ 0x1021 : r << 1;
        }
    }
    return r;
}

static void rede_evento(void *arg, esp_event_base_t base, int32_t id, void *dados)
{
    if (base == IP_EVENT && (id == IP_EVENT_STA_GOT_IP || id == IP_EVENT_ETH_GOT_IP)) {
        tem_ip = true;
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        bool tem_ip_antes = tem_ip;
        tem_ip = false;
        queda_wifi = ((wifi_event_sta_disconnected_t *)dados)->reason;
        quedas += tem_ip_antes;
        if (tem_senha) {
            esp_wifi_connect();
        }
    }
}

#if CONFIG_R36S_EMULADOR
static void rede_inicia(void)
{
    esp_netif_config_t cfg = ESP_NETIF_DEFAULT_ETH();
    placa = esp_netif_new(&cfg);
    eth_mac_config_t mac_cfg = ETH_MAC_DEFAULT_CONFIG();
    eth_phy_config_t phy_cfg = ETH_PHY_DEFAULT_CONFIG();
    phy_cfg.autonego_timeout_ms = 100;
    esp_eth_config_t eth_cfg = ETH_DEFAULT_CONFIG(esp_eth_mac_new_openeth(&mac_cfg),
                                                  esp_eth_phy_new_generic(&phy_cfg));
    esp_eth_handle_t eth;
    ESP_ERROR_CHECK(esp_eth_driver_install(&eth_cfg, &eth));
    ESP_ERROR_CHECK(esp_netif_attach(placa, esp_eth_new_netif_glue(eth)));
    ESP_ERROR_CHECK(esp_eth_start(eth));
}

static void rede_conecta(const char *nome, const char *senha)
{
}
#else
static void rede_inicia(void)
{
    placa = esp_netif_create_default_wifi_sta();
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_start());
    /* Sem economia de energia: ela atrasa os pacotes em ate 100 ms */
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    if (esp_reset_reason() == ESP_RST_BROWNOUT) {
        /* A porta USB nao aguentou o pico do radio: transmite mais fraco (8,5 dBm) */
        esp_wifi_set_max_tx_power(34);
    }
}

static void rede_conecta(const char *nome, const char *senha)
{
    wifi_config_t cfg = {0};
    memcpy(cfg.sta.ssid, nome, strnlen(nome, sizeof(cfg.sta.ssid)));
    /* Com mais de um ponto de acesso, fica no de sinal mais forte */
    cfg.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;
    cfg.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
    memcpy(cfg.sta.password, senha, strnlen(senha, sizeof(cfg.sta.password)));
    tem_ip = false;
    esp_wifi_set_config(WIFI_IF_STA, &cfg);
    /* Se ja estava conectado, o evento de desconexao chama a conexao nova */
    if (esp_wifi_disconnect() != ESP_OK || esp_wifi_connect() != ESP_OK) {
        esp_wifi_connect();
    }
}
#endif

static void serial_envia(uint8_t tipo, const uint8_t *dados, uint8_t n)
{
    uint8_t q[4 + 16 + 2] = {0xA5, 0x5A, tipo, n};
    memcpy(q + 4, dados, n);
    uint16_t c = crc16(q + 2, n + 2);
    q[4 + n] = c >> 8;
    q[5 + n] = c;
    uart_write_bytes(SERIAL, q, n + 6);
}

static void quadro(uint8_t tipo, uint8_t *dados, uint8_t n)
{
    static char atual[104];
    if (tipo == 'E' && n == 6) {
        ouviu_r36s = esp_timer_get_time();
        mudou |= memcmp(estado, dados, 6) != 0;
        memcpy(estado, dados, 6);
    } else if (tipo == 'W' && n >= 2 && n < sizeof(atual) && dados[n - 1] == 0) {
        size_t nome = strlen((char *)dados);
        if (nome + 1 >= n || (tem_senha && memcmp(atual, dados, n) == 0)) {
            return;  /* o R36S repete o pedido; so conecta quando muda */
        }
        memset(atual, 0, sizeof(atual));
        memcpy(atual, dados, n);
        tem_senha = true;
        tem_pc = false;
        rede_conecta(atual, atual + nome + 1);
    }
}

static void serial_le(void)
{
    static uint8_t q[4 + 255 + 2];
    static size_t n;
    uint8_t lido[128];
    /* Espera ate 1 ms pelo primeiro byte e depois pega tudo o que ja chegou */
    int k = uart_read_bytes(SERIAL, lido, 1, 1);
    if (k == 1) {
        int resto = uart_read_bytes(SERIAL, lido + 1, sizeof(lido) - 1, 0);
        k += resto > 0 ? resto : 0;
    }
    for (int i = 0; i < k; i++) {
        q[n++] = lido[i];
        if (n == 1 && q[0] != 0xA5) {
            n = 0;
        } else if (n == 2 && q[1] != 0x5A) {
            n = q[1] == 0xA5;
        } else if (n >= 4 && n == (size_t)q[3] + 6) {
            if (crc16(q + 2, q[3] + 2) == (q[n - 2] << 8 | q[n - 1])) {
                quadros++;
                quadro(q[2], q + 4, q[3]);
            }
            n = 0;
        }
    }
}

static void oi(uint32_t ip)
{
    struct sockaddr_in para = {.sin_family = AF_INET, .sin_port = htons(PORTA)};
    para.sin_addr.s_addr = ip;
    sendto(sock, "R36SO", 5, 0, (struct sockaddr *)&para, sizeof(para));
}

static void procura(int64_t agora)
{
    static int64_t anuncio, passo;
    static uint8_t fim = 1;
    if (agora - anuncio > 300000) {
        anuncio = agora;
        oi(INADDR_BROADCAST);
        if (pc.sin_addr.s_addr) {
            oi(pc.sin_addr.s_addr);  /* o ultimo PC conhecido */
        }
    }
    /* Alguns roteadores nao repassam anuncios: pergunta tambem um por um */
    if (agora - passo > 15000) {
        passo = agora;
        esp_netif_ip_info_t info;
        if (esp_netif_get_ip_info(placa, &info) == ESP_OK) {
            oi((info.ip.addr & htonl(0xFFFFFF00)) | htonl(fim));
        }
        fim = fim == 254 ? 1 : fim + 1;
    }
}

static void rede_le(int64_t agora)
{
    uint8_t d[64];
    struct sockaddr_in de;
    socklen_t tam = sizeof(de);
    int n;
    while ((n = recvfrom(sock, d, sizeof(d), 0, (struct sockaddr *)&de, &tam)) >= 0) {
        if (n == 7 && memcmp(d, "R36SU", 5) == 0 && tem_pc && !atualizando
            && de.sin_addr.s_addr == pc.sin_addr.s_addr && (d[5] << 8 | d[6]) != VERSAO) {
            atualizando = 1;
            if (xTaskCreate(atualiza, "atualiza", 10240, NULL, 1, NULL) != pdPASS) {
                atualizando = 2;
            }
            continue;
        }
        if (n < 5 || memcmp(d, "R36SP", 5) != 0) {
            continue;
        }
        if (!tem_pc) {
            pc = de;
            /* Chegou ate o PC: o programa novo presta. Sem isto, a placa volta ao anterior */
            esp_ota_mark_app_valid_cancel_rollback();
            tem_pc = true;
            ouviu_pc = agora;
        } else if (de.sin_addr.s_addr == pc.sin_addr.s_addr) {
            ouviu_pc = agora;
            if (n == 9) {
                uint32_t s = (uint32_t)d[5] << 24 | d[6] << 16 | d[7] << 8 | d[8];
                if (s && seq - s < 256) {
                    int64_t v = (agora - horas[s & 255]) / 100;
                    ping = v > 65535 ? 65535 : v;
                }
            }
        }
    }
}

static void envia_estado(int64_t agora)
{
    uint8_t d[32] = "R36SE";
    seq++;
    horas[seq & 255] = agora;
    memcpy(d + 5, &sessao, 4);
    for (int i = 0; i < 4; i++) {
        d[9 + i] = seq >> (24 - 8 * i);
    }
    d[13] = ping >> 8;
    d[14] = ping;
    memcpy(d + 15, estado, 6);
    /* Para o PC explicar as quedas */
    uint16_t ligada = agora / 1000000;
    d[21] = esp_reset_reason();
    d[22] = queda_wifi;
    d[23] = quedas;
    d[24] = pausas_serial;
    d[25] = sinal;
    d[26] = ligada >> 8;
    d[27] = ligada;
    d[28] = tem_pc;
    d[29] = VERSAO >> 8;
    d[30] = VERSAO & 255;
    d[31] = atualizando;
    sendto(sock, d, sizeof(d), 0, (struct sockaddr *)&pc, sizeof(pc));
    enviou = agora;
    mudou = false;
}

static void conta_situacao(int64_t agora)
{
    static int64_t ultima;
    if (agora - ultima < 200000) {
        return;
    }
    ultima = agora;
#if !CONFIG_R36S_EMULADOR
    int s_wifi;
    if (tem_ip && esp_wifi_sta_get_rssi(&s_wifi) == ESP_OK) {
        sinal = s_wifi;
    }
#endif
    uint8_t s = !tem_senha ? SEM_SENHA : !tem_ip ? LIGANDO : !tem_pc ? PROCURANDO : CONECTADO;
    uint8_t d[7] = {s, ping >> 8, ping};
    memcpy(d + 3, &pc.sin_addr.s_addr, 4);
    serial_envia('S', d, sizeof(d));
    uint8_t extra[4] = {esp_reset_reason(), queda_wifi, quadros >> 8, quadros};
    serial_envia('D', extra, sizeof(extra));
}

void app_main(void)
{
    if (nvs_flash_init() != ESP_OK) {
        nvs_flash_erase();
        nvs_flash_init();
    }
    uart_config_t serial = {
        .baud_rate = 115200, .data_bits = UART_DATA_8_BITS, .stop_bits = UART_STOP_BITS_1,
        .source_clk = UART_SCLK_DEFAULT,
    };
    ESP_ERROR_CHECK(uart_driver_install(SERIAL, 1024, 1024, 0, NULL, 0));
    ESP_ERROR_CHECK(uart_param_config(SERIAL, &serial));
    /* Sem console, a partida do ESP-IDF desliga os pinos da serial: religa os dois */
    ESP_ERROR_CHECK(uart_set_pin(SERIAL, 1, 3, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE));
    uart_set_rx_timeout(SERIAL, 2);
    uart_set_rx_full_threshold(SERIAL, 12);  /* tamanho de um quadro de estado */

    conta_situacao(esp_timer_get_time() + 200000);  /* da sinal de vida antes de ligar o radio */

    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, ESP_EVENT_ANY_ID, rede_evento, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, rede_evento, NULL));
    rede_inicia();

    sock = socket(AF_INET, SOCK_DGRAM, 0);
    int sim = 1;
    setsockopt(sock, SOL_SOCKET, SO_BROADCAST, &sim, sizeof(sim));
    fcntl(sock, F_SETFL, O_NONBLOCK);
    /* Prioridade de voz no Wi-Fi: passa na frente de downloads e videos */
    int prioridade = 0xE0;
    setsockopt(sock, IPPROTO_IP, IP_TOS, &prioridade, sizeof(prioridade));
    sessao = esp_random();

    while (true) {
        serial_le();
        int64_t agora = esp_timer_get_time();
        conta_situacao(agora);
        if (!tem_senha || !tem_ip) {
            tem_pc = false;
            continue;
        }
        rede_le(agora);
        if (tem_pc && agora - ouviu_pc > PC_MUDO_US) {
            tem_pc = false;
        }
        static bool serial_viva;
        bool viva = agora - ouviu_r36s <= SERIAL_MUDA_US;
        pausas_serial += serial_viva && !viva;
        serial_viva = viva;
        if (!viva) {
            /* Sem o R36S nao ha o que mandar; o PC solta os botoes sozinho */
            ouviu_pc = agora;
            continue;
        }
        if (!tem_pc) {
            procura(agora);
        }
        /* Mesmo sem resposta, continua mandando ao ultimo PC: a volta e imediata */
        if (!pc.sin_addr.s_addr) {
            continue;
        }
        if (mudou || agora - enviou >= REPETE_US) {
            envia_estado(agora);
        }
    }
}
