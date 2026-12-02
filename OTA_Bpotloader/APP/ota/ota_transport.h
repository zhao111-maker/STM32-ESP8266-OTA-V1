#ifndef OTA_TRANSPORT_H
#define OTA_TRANSPORT_H

#include "main.h"

HAL_StatusTypeDef OTA_TransportInit(void);
HAL_StatusTypeDef OTA_TransportRead(UART_HandleTypeDef *uart,
                                    uint8_t *data,
                                    uint16_t capacity,
                                    uint16_t *received);
void OTA_TransportRxCompleteCallback(UART_HandleTypeDef *uart);
void OTA_TransportReset(UART_HandleTypeDef *uart);

#endif
