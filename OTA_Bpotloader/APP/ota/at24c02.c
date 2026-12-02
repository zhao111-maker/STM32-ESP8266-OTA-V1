#include "at24c02.h"
#include "i2c.h"
#include <string.h>

static AT24C02_Error at24c02LastError = AT24C02_ERROR_NONE;

/* AT24C02 can NACK its address while the internal write cycle is running.
 * Poll until it ACKs, with a bounded timeout so a bus fault cannot hang OTA. */
static HAL_StatusTypeDef AT24C02_WaitReady(void)
{
    uint32_t elapsedMs = 0U;
    HAL_StatusTypeDef status;

    while (elapsedMs < 100U)
    {
        status = HAL_I2C_IsDeviceReady(&hi2c1, OTA_EEPROM_HAL_ADDRESS, 1U, 5U);
        if (status == HAL_OK)
        {
            return HAL_OK;
        }

        HAL_Delay(1U);
        elapsedMs++;
    }

    return HAL_TIMEOUT;
}

AT24C02_Error AT24C02_GetLastError(void)
{
    return at24c02LastError;
}

static uint32_t AT24C02_RecordCrc32(const uint8_t *record)
{
    uint32_t crc = 0xFFFFFFFFUL;
    uint8_t i;
    uint8_t bit;

    for (i = 0U; i < OTA_EEPROM_VERSION_OFFSET + 1U; ++i)
    {
        crc ^= record[i];
        for (bit = 0U; bit < 8U; ++bit)
        {
            crc = (crc >> 1) ^ ((crc & 1U) ? 0xEDB88320UL : 0U);
        }
    }
    for (i = OTA_EEPROM_SOURCE_OFFSET; i < OTA_EEPROM_RECORD_CRC_OFFSET; ++i)
    {
        crc ^= record[i];
        for (bit = 0U; bit < 8U; ++bit)
        {
            crc = (crc >> 1) ^ ((crc & 1U) ? 0xEDB88320UL : 0U);
        }
    }
    return crc ^ 0xFFFFFFFFUL;
}

HAL_StatusTypeDef AT24C02_Write(uint8_t address, const uint8_t *data, uint16_t length)
{
    uint16_t offset = 0U;
    at24c02LastError = AT24C02_ERROR_NONE;
    if (data == NULL || length == 0U || ((uint16_t)address + length) > 256U)
    {
        at24c02LastError = AT24C02_ERROR_ARGUMENT;
        return HAL_ERROR;
    }

    while (offset < length)
    {
        uint16_t pageLeft = OTA_EEPROM_PAGE_SIZE - ((address + offset) % OTA_EEPROM_PAGE_SIZE);
        uint16_t chunk = ((length - offset) < pageLeft) ? (length - offset) : pageLeft;
        HAL_StatusTypeDef status = HAL_I2C_Mem_Write(&hi2c1, OTA_EEPROM_HAL_ADDRESS,
                            (uint16_t)(address + offset), I2C_MEMADD_SIZE_8BIT,
                            (uint8_t *)&data[offset], chunk, 100U);
        if (status != HAL_OK)
        {
            at24c02LastError = AT24C02_ERROR_WRITE;
            return status;
        }
        status = AT24C02_WaitReady();
        if (status != HAL_OK)
        {
            at24c02LastError = AT24C02_ERROR_READY;
            return status;
        }
        offset += chunk;
    }
    return HAL_OK;
}

HAL_StatusTypeDef AT24C02_Read(uint8_t address, uint8_t *data, uint16_t length)
{
    HAL_StatusTypeDef status;
    at24c02LastError = AT24C02_ERROR_NONE;
    if (data == NULL || length == 0U || ((uint16_t)address + length) > 256U)
    {
        at24c02LastError = AT24C02_ERROR_ARGUMENT;
        return HAL_ERROR;
    }
    status = HAL_I2C_Mem_Read(&hi2c1, OTA_EEPROM_HAL_ADDRESS, address,
                              I2C_MEMADD_SIZE_8BIT, data, length, 100U);
    if (status != HAL_OK)
    {
        at24c02LastError = AT24C02_ERROR_READ;
    }
    return status;
}

HAL_StatusTypeDef AT24C02_SetUpdateState(OTA_EepromState state,
                                          OTA_Source source,
                                          uint32_t imageLength,
                                          uint32_t imageCrc32)
{
    uint8_t record[OTA_EEPROM_RECORD_SIZE] = {0};
    uint32_t recordCrc;
    uint8_t verifyRecord[OTA_EEPROM_RECORD_SIZE];
    HAL_StatusTypeDef status;
    at24c02LastError = AT24C02_ERROR_NONE;
    if ((state != OTA_EEPROM_STATE_EMPTY &&
         state != OTA_EEPROM_STATE_RECEIVING &&
         state != OTA_EEPROM_STATE_PENDING) ||
        (state == OTA_EEPROM_STATE_EMPTY && source != OTA_SOURCE_NONE) ||
        (state != OTA_EEPROM_STATE_EMPTY &&
         source != OTA_SOURCE_UART && source != OTA_SOURCE_WIFI))
    {
        at24c02LastError = AT24C02_ERROR_ARGUMENT;
        return HAL_ERROR;
    }

    record[0] = (uint8_t)(OTA_EEPROM_MAGIC);
    record[1] = (uint8_t)(OTA_EEPROM_MAGIC >> 8);
    record[2] = (uint8_t)(OTA_EEPROM_MAGIC >> 16);
    record[3] = (uint8_t)(OTA_EEPROM_MAGIC >> 24);
    record[OTA_EEPROM_VERSION_OFFSET] = OTA_EEPROM_VERSION;
    record[OTA_EEPROM_STATE_OFFSET] = (uint8_t)state;
    record[OTA_EEPROM_SOURCE_OFFSET] = (uint8_t)source;
    record[7] = 0U;
    record[OTA_EEPROM_LENGTH_OFFSET] = (uint8_t)imageLength;
    record[OTA_EEPROM_LENGTH_OFFSET + 1U] = (uint8_t)(imageLength >> 8);
    record[OTA_EEPROM_LENGTH_OFFSET + 2U] = (uint8_t)(imageLength >> 16);
    record[OTA_EEPROM_LENGTH_OFFSET + 3U] = (uint8_t)(imageLength >> 24);
    record[OTA_EEPROM_IMAGE_CRC_OFFSET] = (uint8_t)imageCrc32;
    record[OTA_EEPROM_IMAGE_CRC_OFFSET + 1U] = (uint8_t)(imageCrc32 >> 8);
    record[OTA_EEPROM_IMAGE_CRC_OFFSET + 2U] = (uint8_t)(imageCrc32 >> 16);
    record[OTA_EEPROM_IMAGE_CRC_OFFSET + 3U] = (uint8_t)(imageCrc32 >> 24);
    /* State is a commit byte: write it only after the complete metadata record. */
    recordCrc = AT24C02_RecordCrc32(record);
    record[OTA_EEPROM_RECORD_CRC_OFFSET] = (uint8_t)recordCrc;
    record[OTA_EEPROM_RECORD_CRC_OFFSET + 1U] = (uint8_t)(recordCrc >> 8);
    record[OTA_EEPROM_RECORD_CRC_OFFSET + 2U] = (uint8_t)(recordCrc >> 16);
    record[OTA_EEPROM_RECORD_CRC_OFFSET + 3U] = (uint8_t)(recordCrc >> 24);
    record[OTA_EEPROM_STATE_OFFSET] = OTA_EEPROM_STATE_EMPTY;
    if (AT24C02_Write(OTA_EEPROM_STATE_ADDRESS, record, sizeof(record)) != HAL_OK)
    {
        return HAL_ERROR;
    }
    /* A valid state byte appears only after the complete metadata record. */
    {
        uint8_t commitState = (uint8_t)state;
        status = AT24C02_Write((uint8_t)(OTA_EEPROM_STATE_ADDRESS + OTA_EEPROM_STATE_OFFSET),
                               &commitState, 1U);
        if (status != HAL_OK)
        {
            return status;
        }
    }

    record[OTA_EEPROM_STATE_OFFSET] = (uint8_t)state;
    status = AT24C02_Read(OTA_EEPROM_STATE_ADDRESS, verifyRecord, sizeof(verifyRecord));
    if (status != HAL_OK)
    {
        return status;
    }
    if (memcmp(record, verifyRecord, sizeof(record)) != 0)
    {
        at24c02LastError = AT24C02_ERROR_VERIFY;
        return HAL_ERROR;
    }
    return HAL_OK;
}
