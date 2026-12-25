idf_component_register(SRCS "main.c" INCLUDE_DIRS "."
    PRIV_REQUIRES esp_wifi esp_eth esp_netif esp_event esp_timer nvs_flash esp_driver_uart lwip
        app_update esp_https_ota esp_http_client mbedtls bt)
