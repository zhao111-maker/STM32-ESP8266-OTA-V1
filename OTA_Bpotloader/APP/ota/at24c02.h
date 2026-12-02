#ifndef AT24C02_H
#define AT24C02_H

#include "main.h"
#include "ota_config.h"

typedef enum
{
    AT24C02_ERROR_NONE = 0U,
    AT24C02_ERROR_ARGUMENT,
    AT24C02_ERROR_WRITE,
    AT24C02_ERROR_READY,
    AT24C02_ERROR_READ,
    AT24C02_ERROR_VERIFY
} AT24C02_Error;

HAL_StatusTypeDef AT24C02_Write(uint8_t address, const uint8_t *data, uint16_t length);
HAL_StatusTypeDef AT24C02_Read(uint8_t address, uint8_t *data, uint16_t length);
HAL_StatusTypeDef AT24C02_SetUpdateState(OTA_EepromState state,
                                          OTA_Source source,
                                          uint32_t imageLength,
                                          uint32_t imageCrc32);
AT24C02_Error AT24C02_GetLastError(void);

#endif
