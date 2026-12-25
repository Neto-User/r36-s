/* Transmissor sem fio do R36S.
 *
 * O R36S manda pela serial USB o nome e a senha do Wi-Fi e o estado dos botoes.
 * Este programa repassa o estado ao receptor.py por um de dois caminhos:
 *   Bluetooth: direto ate o notebook, sem roteador;
 *   Wi-Fi: acha o receptor.py na rede e manda por UDP. Tambem serve para atualizar a placa.
 * Cada partida usa um radio so, porque juntos eles dividem a antena e atrasam. Se o notebook
 * nao aparece, a placa reinicia no outro caminho. A senha nunca fica gravada aqui.
 *
 * Serial, nos dois sentidos, a 115200:
 *   A5 5A tipo tamanho dados... crc16 (tipo, tamanho e dados entram no CRC)
 *   recebe 'W' nome 0 senha 0 | 'E' estado de 6 bytes
 *   envia  'S' situacao, ping em decimos de ms (2 bytes), IP do PC (4 bytes)
 *          'D' motivo da ultima partida, motivo da ultima queda do Wi-Fi,
 *              quadros bons recebidos (2 bytes), endereco Bluetooth (6 bytes)
 *
 * Bluetooth (porta serial SPP, canal 1): os mesmos quadros da serial
 *   envia  'E' o pacote do Wi-Fi sem o texto inicial | recebe 'P' seq | 'U' versao
 */
#include <errno.h>
#include <fcntl.h>
#include <string.h>
#include "driver/uart.h"
#include "esp_crt_bundle.h"
#include "esp_event.h"
#include "esp_https_ota.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_ota_ops.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/stream_buffer.h"
#include "freertos/task.h"
#include "lwip/sockets.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "sdkconfig.h"
#if CONFIG_R36S_EMULADOR
#include "esp_eth.h"
#else
#include "esp_bt.h"
#include "esp_bt_main.h"
#include "esp_gap_bt_api.h"
#include "esp_spp_api.h"
#endif

#define VERSAO 3  /* igual a do arquivo placa.versao; aumentar a cada programa novo */
#define SERIAL UART_NUM_0
#define PORTA 36036
#define REPETE_US 10000        /* repete o estado, para cobrir pacotes perdidos */
#define SERIAL_MUDA_US 300000  /* sem noticias do R36S: para de transmitir */
#define PC_MUDO_US 2000000

#define PROCURA_BT_US 40000000   /* sem notebook, quanto tempo fica em cada caminho */
#define PROCURA_WIFI_US 40000000

/* Como a placa parte. PADRAO: no caminho em que o notebook apareceu por ultimo */
enum { PADRAO, POR_BT, POR_WIFI, ATUALIZAR };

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
static bool por_bt;               /* o caminho desta partida */
static bool vai_atualizar;
static uint8_t endereco_bt[6];
static volatile bool bt_aberto;
static StreamBufferHandle_t bt_chegou;
static volatile int bt_no_ar;     /* envios que o radio ainda nao terminou */

static uint8_t nota_le(const char *nome)
{
    uint8_t v = PADRAO;
    nvs_handle_t h;
    if (nvs_open("r36s", NVS_READONLY, &h) == ESP_OK) {
        nvs_get_u8(h, nome, &v);
        nvs_close(h);
    }
    return v;
}

static void nota_grava(const char *nome, uint8_t v)
{
    nvs_handle_t h;
    if (nota_le(nome) != v && nvs_open("r36s", NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_u8(h, nome, v);
        nvs_commit(h);
        nvs_close(h);
    }
}

static void reinicia_em(uint8_t como)
{
    nota_grava("proxima", como);
    esp_restart();
}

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
    vTaskDelay(pdMS_TO_TICKS(3000));  /* da tempo de contar ao PC */
    esp_restart();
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

static void pc_apareceu(void)
{
    tem_pc = true;
    if (!atualizando) {
        nota_grava("ultimo", por_bt ? POR_BT : POR_WIFI);
    }
    /* Chegou ate o PC: o programa novo presta. Sem isto, a placa volta ao anterior */
    esp_ota_mark_app_valid_cancel_rollback();
}

/* O PC devolve o numero do pacote: da o tempo de ida e volta */
static void mede_ping(const uint8_t *d, int64_t agora)
{
    uint32_t s = (uint32_t)d[0] << 24 | d[1] << 16 | d[2] << 8 | d[3];
    if (s && seq - s < 256) {
        int64_t v = (agora - horas[s & 255]) / 100;
        ping = v > 65535 ? 65535 : v;
    }
}

static void quadro_do_pc(uint8_t tipo, uint8_t *dados, uint8_t n)
{
    if (tipo == 'P' && n == 4) {
        mede_ping(dados, esp_timer_get_time());
    } else if (tipo == 'U' && n == 2 && (dados[0] << 8 | dados[1]) != VERSAO) {
        reinicia_em(ATUALIZAR);
    }
}

static void quadro(uint8_t tipo, uint8_t *dados, uint8_t n)
{
    static char atual[104];
    quadros++;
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
        if (!por_bt) {
            tem_pc = false;
            rede_conecta(atual, atual + nome + 1);
        }
    }
}

typedef struct {
    uint8_t q[4 + 255 + 2];
    size_t n;
} leitor_t;

static void le_quadros(leitor_t *l, const uint8_t *lido, int k,
                       void (*chama)(uint8_t, uint8_t *, uint8_t))
{
    uint8_t *q = l->q;
    for (int i = 0; i < k; i++) {
        q[l->n++] = lido[i];
        if (l->n == 1 && q[0] != 0xA5) {
            l->n = 0;
        } else if (l->n == 2 && q[1] != 0x5A) {
            l->n = q[1] == 0xA5;
        } else if (l->n >= 4 && l->n == (size_t)q[3] + 6) {
            size_t n = l->n;
            l->n = 0;
            if (crc16(q + 2, q[3] + 2) == (q[n - 2] << 8 | q[n - 1])) {
                chama(q[2], q + 4, q[3]);
            }
        }
    }
}

static void serial_le(void)
{
    static leitor_t leitor;
    uint8_t lido[128];
    /* Espera ate 1 ms pelo primeiro byte e depois pega tudo o que ja chegou */
    int k = uart_read_bytes(SERIAL, lido, 1, 1);
    if (k == 1) {
        int resto = uart_read_bytes(SERIAL, lido + 1, sizeof(lido) - 1, 0);
        k += resto > 0 ? resto : 0;
    }
    le_quadros(&leitor, lido, k, quadro);
}

/* ---- Bluetooth. bt_inicia, bt_manda e os avisos bt_aberto, bt_chegou e bt_no_ar ---- */

#if CONFIG_R36S_EMULADOR
/* O emulador nao tem radio: uma conexao TCP faz o papel da porta serial Bluetooth */
static int bt_sock = -1;

static void bt_tarefa(void *arg)
{
    int escuta = socket(AF_INET, SOCK_STREAM, 0);
    struct sockaddr_in aqui = {.sin_family = AF_INET, .sin_port = htons(36037)};
    bind(escuta, (struct sockaddr *)&aqui, sizeof(aqui));
    listen(escuta, 1);
    while (true) {
        bt_sock = accept(escuta, NULL, NULL);
        int sim = 1;
        setsockopt(bt_sock, IPPROTO_TCP, TCP_NODELAY, &sim, sizeof(sim));
        bt_no_ar = 0;
        bt_aberto = true;
        uint8_t d[64];
        int n;
        while ((n = recv(bt_sock, d, sizeof(d), 0)) > 0) {
            xStreamBufferSend(bt_chegou, d, n, 0);
        }
        bt_aberto = false;
        close(bt_sock);
    }
}

static void bt_inicia(void)
{
    rede_inicia();
    xTaskCreate(bt_tarefa, "bt", 4096, NULL, 5, NULL);
}

static void bt_manda(uint8_t *q, int n)
{
    send(bt_sock, q, n, MSG_DONTWAIT);
}
#else
static uint32_t bt_porta;

static void bt_gap(esp_bt_gap_cb_event_t evento, esp_bt_gap_cb_param_t *p)
{
    /* A placa nao tem tela nem teclado: aceita o emparelhamento que o Windows pedir */
    if (evento == ESP_BT_GAP_CFM_REQ_EVT) {
        esp_bt_gap_ssp_confirm_reply(p->cfm_req.bda, true);
    } else if (evento == ESP_BT_GAP_PIN_REQ_EVT) {
        esp_bt_pin_code_t pin = {'1', '2', '3', '4'};
        esp_bt_gap_pin_reply(p->pin_req.bda, true, 4, pin);
    }
}

static void bt_spp(esp_spp_cb_event_t evento, esp_spp_cb_param_t *p)
{
    switch (evento) {
    case ESP_SPP_INIT_EVT:
        esp_spp_start_srv(ESP_SPP_SEC_NONE, ESP_SPP_ROLE_SLAVE, 1, "Controle R36S");
        break;
    case ESP_SPP_START_EVT:
        esp_bt_gap_set_device_name("Controle R36S");
        esp_bt_gap_set_scan_mode(ESP_BT_CONNECTABLE, ESP_BT_GENERAL_DISCOVERABLE);
        break;
    case ESP_SPP_SRV_OPEN_EVT:
        if (p->srv_open.status == ESP_SPP_SUCCESS) {
            bt_porta = p->srv_open.handle;
            bt_no_ar = 0;
            bt_aberto = true;
            /* Pede ao notebook uma vez de falar a cada 5 ms e para de procurar outros */
            esp_bt_gap_set_qos(p->srv_open.rem_bda, 8);
            esp_bt_gap_set_scan_mode(ESP_BT_NON_CONNECTABLE, ESP_BT_NON_DISCOVERABLE);
        }
        break;
    case ESP_SPP_CLOSE_EVT:
        bt_aberto = false;
        esp_bt_gap_set_scan_mode(ESP_BT_CONNECTABLE, ESP_BT_GENERAL_DISCOVERABLE);
        break;
    case ESP_SPP_DATA_IND_EVT:
        xStreamBufferSend(bt_chegou, p->data_ind.data, p->data_ind.len, 0);
        break;
    case ESP_SPP_WRITE_EVT:
        /* Com o radio cheio, espera ele avisar que esvaziou */
        bt_no_ar = p->write.cong ? 99 : 0;
        break;
    case ESP_SPP_CONG_EVT:
        if (!p->cong.cong) {
            bt_no_ar = 0;
        }
        break;
    default:
        break;
    }
}

static void bt_inicia(void)
{
    esp_bt_controller_mem_release(ESP_BT_MODE_BLE);
    esp_bt_controller_config_t radio = BT_CONTROLLER_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_bt_controller_init(&radio));
    ESP_ERROR_CHECK(esp_bt_controller_enable(ESP_BT_MODE_CLASSIC_BT));
    if (esp_reset_reason() != ESP_RST_BROWNOUT) {
        esp_bredr_tx_power_set(ESP_PWR_LVL_P3, ESP_PWR_LVL_P9);
    }
    esp_bluedroid_config_t cfg = BT_BLUEDROID_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_bluedroid_init_with_cfg(&cfg));
    ESP_ERROR_CHECK(esp_bluedroid_enable());
    ESP_ERROR_CHECK(esp_bt_gap_register_callback(bt_gap));
    esp_bt_io_cap_t sem_tela = ESP_BT_IO_CAP_NONE;
    esp_bt_gap_set_security_param(ESP_BT_SP_IOCAP_MODE, &sem_tela, sizeof(uint8_t));
    ESP_ERROR_CHECK(esp_spp_register_callback(bt_spp));
    esp_spp_cfg_t spp = {.mode = ESP_SPP_MODE_CB, .enable_l2cap_ertm = false};
    ESP_ERROR_CHECK(esp_spp_enhanced_init(&spp));
}

static void bt_manda(uint8_t *q, int n)
{
    bt_no_ar++;
    if (esp_spp_write(bt_porta, n, q) != ESP_OK) {
        bt_no_ar--;
    }
}
#endif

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
        bool do_pc = tem_pc && !atualizando && de.sin_addr.s_addr == pc.sin_addr.s_addr;
        if (n == 7 && memcmp(d, "R36SU", 5) == 0 && do_pc && (d[5] << 8 | d[6]) != VERSAO) {
            reinicia_em(ATUALIZAR);
        } else if (n == 5 && memcmp(d, "R36SB", 5) == 0 && do_pc) {
            reinicia_em(POR_BT);  /* o PC tem Bluetooth e ja sabe o endereco da placa */
        }
        if (n < 5 || memcmp(d, "R36SP", 5) != 0) {
            continue;
        }
        if (!tem_pc) {
            pc = de;
            pc_apareceu();
            ouviu_pc = agora;
        } else if (de.sin_addr.s_addr == pc.sin_addr.s_addr) {
            ouviu_pc = agora;
            if (n == 9) {
                mede_ping(d + 5, agora);
            }
        }
    }
}

static void envia_estado(int64_t agora)
{
    uint8_t d[38] = "R36SE";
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
    memcpy(d + 32, endereco_bt, 6);
    if (por_bt) {
        uint8_t q[4 + sizeof(d) - 5 + 2] = {0xA5, 0x5A, 'E', sizeof(d) - 5};
        memcpy(q + 4, d + 5, sizeof(d) - 5);
        uint16_t c = crc16(q + 2, sizeof(d) - 5 + 2);
        q[sizeof(q) - 2] = c >> 8;
        q[sizeof(q) - 1] = c;
        bt_manda(q, sizeof(q));
    } else {
        sendto(sock, d, sizeof(d), 0, (struct sockaddr *)&pc, sizeof(pc));
    }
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
    if (!por_bt && tem_ip && esp_wifi_sta_get_rssi(&s_wifi) == ESP_OK) {
        sinal = s_wifi;
    }
#endif
    uint8_t s = tem_pc ? CONECTADO : por_bt ? PROCURANDO : !tem_senha ? SEM_SENHA
              : !tem_ip ? LIGANDO : PROCURANDO;
    uint8_t d[7] = {s, ping >> 8, ping};
    memcpy(d + 3, &pc.sin_addr.s_addr, 4);
    serial_envia('S', d, sizeof(d));
    uint8_t extra[10] = {esp_reset_reason(), queda_wifi, quadros >> 8, quadros};
    memcpy(extra + 4, endereco_bt, 6);
    serial_envia('D', extra, sizeof(extra));
}

/* Sem notebook por este caminho, tenta o outro. So com o R36S ligado e mandando botoes */
static void troca_de_caminho(int64_t agora, bool viva)
{
    static int64_t desde;
    if (tem_pc || !viva || atualizando || vai_atualizar || !desde) {
        desde = agora;
    } else if (agora - desde > (por_bt ? PROCURA_BT_US : PROCURA_WIFI_US)) {
        reinicia_em(por_bt ? POR_WIFI : POR_BT);
    }
}

static bool r36s_vivo(int64_t agora)
{
    static bool antes;
    bool viva = agora - ouviu_r36s <= SERIAL_MUDA_US;
    pausas_serial += antes && !viva;
    antes = viva;
    return viva;
}

static void passo_bt(int64_t agora, bool viva)
{
    static leitor_t leitor;
    uint8_t d[64];
    size_t n;
    while ((n = xStreamBufferReceive(bt_chegou, d, sizeof(d), 0)) > 0) {
        if (bt_aberto) {
            le_quadros(&leitor, d, n, quadro_do_pc);
        }
    }
    if (tem_pc && !bt_aberto) {
        tem_pc = false;
        leitor.n = 0;
        ping = 0;
    } else if (!tem_pc && bt_aberto) {
        pc_apareceu();
    }
    if (agora - enviou > 500000) {
        bt_no_ar = 0;  /* o aviso do radio se perdeu: nao fica mudo para sempre */
    }
    /* Nunca junta fila no radio: se ele atrasa, o proximo envio ja leva o estado mais novo */
    if (tem_pc && viva && bt_no_ar < 2 && (mudou || agora - enviou >= REPETE_US)) {
        envia_estado(agora);
    }
}

static void passo_wifi(int64_t agora, bool viva)
{
    if (!tem_senha || !tem_ip) {
        tem_pc = false;
        return;
    }
    if (vai_atualizar) {
        vai_atualizar = false;
        atualizando = 1;
        if (xTaskCreate(atualiza, "atualiza", 10240, NULL, 1, NULL) != pdPASS) {
            atualizando = 2;
        }
    }
    rede_le(agora);
    if (tem_pc && agora - ouviu_pc > PC_MUDO_US) {
        tem_pc = false;
    }
    if (!viva) {
        /* Sem o R36S nao ha o que mandar; o PC solta os botoes sozinho */
        ouviu_pc = agora;
        return;
    }
    if (!tem_pc) {
        procura(agora);
    }
    /* Mesmo sem resposta, continua mandando ao ultimo PC: a volta e imediata */
    if (pc.sin_addr.s_addr && (mudou || agora - enviou >= REPETE_US)) {
        envia_estado(agora);
    }
}

void app_main(void)
{
    if (nvs_flash_init() != ESP_OK) {
        nvs_flash_erase();
        nvs_flash_init();
    }
    uint8_t como = nota_le("proxima");
    nota_grava("proxima", PADRAO);
    if (como == PADRAO) {
        como = nota_le("ultimo");
    }
    vai_atualizar = como == ATUALIZAR;
    por_bt = como != POR_WIFI && como != ATUALIZAR;
    esp_reset_reason_t motivo = esp_reset_reason();
    if (motivo == ESP_RST_PANIC || motivo == ESP_RST_INT_WDT || motivo == ESP_RST_TASK_WDT) {
        por_bt = false;  /* se o Bluetooth derrubou a placa, ela ainda funciona pelo Wi-Fi */
    }
    esp_read_mac(endereco_bt, ESP_MAC_BT);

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
    bt_chegou = xStreamBufferCreate(512, 1);
    if (por_bt) {
        bt_inicia();
    } else {
        rede_inicia();
    }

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
        bool viva = r36s_vivo(agora);
        if (por_bt) {
            passo_bt(agora, viva);
        } else {
            passo_wifi(agora, viva);
        }
        troca_de_caminho(agora, viva);
    }
}
