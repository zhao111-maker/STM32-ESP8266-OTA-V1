#ifndef USART_H
#define USART_H

#include "main.h"

extern UART_HandleTypeDef huart1;
extern UART_HandleTypeDef huart3;
extern DMA_HandleTypeDef hdma_usart1_rx;
extern DMA_HandleTypeDef hdma_usart3_rx;

void MX_DMA_Init(void);
void MX_USART1_UART_Init(void);
void MX_USART3_UART_Init(void);

#endif
