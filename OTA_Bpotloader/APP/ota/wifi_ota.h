#ifndef WIFI_OTA_H
#define WIFI_OTA_H

#include "main.h"

HAL_StatusTypeDef WIFI_Init(void);
void WIFI_Process(void);
uint8_t WIFI_IsReady(void);
HAL_StatusTypeDef WIFI_SendTcp(const uint8_t *data, uint16_t length);

#endif
