#ifndef W25Q64_H
#define W25Q64_H

#include "main.h"

HAL_StatusTypeDef W25Q64_Init(void);
HAL_StatusTypeDef W25Q64_EraseRange(uint32_t address, uint32_t length);
HAL_StatusTypeDef W25Q64_Write(uint32_t address, const uint8_t *data, uint32_t length);
HAL_StatusTypeDef W25Q64_Read(uint32_t address, uint8_t *data, uint32_t length);

#endif
