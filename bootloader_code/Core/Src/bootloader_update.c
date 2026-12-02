/* Transactional installer: EEPROM PENDING remains set until App is verified. */
#include "bootloader_update.h"
#include "at24c02.h"
#include "w25q64.h"
#include "ota_config.h"
#include "stm32f1xx_hal_flash.h"
#include "stm32f1xx_hal_flash_ex.h"

#define APP_BASE               (0x08008000UL)
#define APP_END                (0x08080000UL)
#define APP_MAX_SIZE           (APP_END - APP_BASE)
#define APP_SRAM_BASE_ADDRESS              (0x20000000UL)
#define APP_SRAM_END_ADDRESS               (0x20010000UL)
#define W25Q_CAPACITY          (0x800000UL)
#define W25Q_IMAGE_BASE        (0x000000UL)
#define EEPROM_ADDR            (0x00U)
#define EEPROM_RECORD_SIZE     OTA_EEPROM_RECORD_SIZE
#define EEPROM_MAGIC           OTA_EEPROM_MAGIC
#define EEPROM_STATE_OFFSET    OTA_EEPROM_STATE_OFFSET
#define EEPROM_SOURCE_OFFSET   OTA_EEPROM_SOURCE_OFFSET
#define EEPROM_LENGTH_OFFSET   OTA_EEPROM_LENGTH_OFFSET
#define EEPROM_IMAGE_CRC_OFFSET OTA_EEPROM_IMAGE_CRC_OFFSET
#define EEPROM_RECORD_CRC_OFFSET OTA_EEPROM_RECORD_CRC_OFFSET
#define APP_INTERNAL_FLASH_PAGE_SIZE        (2048UL)
#define COPY_BUFFER_SIZE       (256U)

static uint32_t ReadLe32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static uint32_t Crc32Update(uint32_t crc, const uint8_t *data, uint32_t length)
{
    uint32_t i;
    uint8_t bit;
    for (i = 0U; i < length; ++i)
    {
        crc ^= data[i];
        for (bit = 0U; bit < 8U; ++bit)
        {
            crc = (crc >> 1) ^ ((crc & 1U) ? 0xEDB88320UL : 0U);
        }
    }
    return crc;
}

static uint32_t RecordCrc32(const uint8_t record[EEPROM_RECORD_SIZE])
{
    uint32_t crc = 0xFFFFFFFFUL;
    crc = Crc32Update(crc, record, 4U);
    crc = Crc32Update(crc, &record[4], 1U);
    crc = Crc32Update(crc, &record[6], 10U);
    return crc ^ 0xFFFFFFFFUL;
}

static uint8_t ReadPendingRecord(uint32_t *imageLength, uint32_t *imageCrc)
{
    uint8_t record[EEPROM_RECORD_SIZE];
    if (AT24C02_Read(EEPROM_ADDR, record, sizeof(record)) != HAL_OK)
    {
        return 0U;
    }
    if (ReadLe32(record) != EEPROM_MAGIC ||
        record[OTA_EEPROM_VERSION_OFFSET] != OTA_EEPROM_VERSION ||
        record[EEPROM_STATE_OFFSET] != OTA_EEPROM_STATE_PENDING ||
        (record[EEPROM_SOURCE_OFFSET] != OTA_SOURCE_UART &&
         record[EEPROM_SOURCE_OFFSET] != OTA_SOURCE_WIFI) ||
        ReadLe32(&record[EEPROM_RECORD_CRC_OFFSET]) != RecordCrc32(record))
    {
        return 0U;
    }
    *imageLength = ReadLe32(&record[EEPROM_LENGTH_OFFSET]);
    *imageCrc = ReadLe32(&record[EEPROM_IMAGE_CRC_OFFSET]);
    return (*imageLength > 0U && *imageLength <= APP_MAX_SIZE &&
            *imageLength <= W25Q_CAPACITY) ? 1U : 0U;
}

static uint8_t IsVectorValid(uint32_t msp, uint32_t reset)
{
    uint32_t resetAddress = reset & ~1UL;
    return ((msp > APP_SRAM_BASE_ADDRESS && msp <= APP_SRAM_END_ADDRESS && (msp & 7U) == 0U) &&
            (reset & 1U) != 0U && resetAddress >= APP_BASE && resetAddress < APP_END) ? 1U : 0U;
}

static HAL_StatusTypeDef CalculateW25qCrc(uint32_t length, uint32_t *result)
{
    uint8_t buffer[COPY_BUFFER_SIZE];
    uint32_t offset = 0U;
    uint32_t crc = 0xFFFFFFFFUL;
    while (offset < length)
    {
        uint32_t count = (length - offset > sizeof(buffer)) ? sizeof(buffer) : length - offset;
        if (W25Q64_Read(W25Q_IMAGE_BASE + offset, buffer, count) != HAL_OK)
        {
            return HAL_ERROR;
        }
        crc = Crc32Update(crc, buffer, count);
        offset += count;
    }
    *result = crc ^ 0xFFFFFFFFUL;
    return HAL_OK;
}

static HAL_StatusTypeDef EraseApp(void)
{
    FLASH_EraseInitTypeDef erase;
    uint32_t pageError = 0U;
    erase.TypeErase = FLASH_TYPEERASE_PAGES;
    erase.PageAddress = APP_BASE;
    erase.NbPages = APP_MAX_SIZE / APP_INTERNAL_FLASH_PAGE_SIZE;
    return HAL_FLASHEx_Erase(&erase, &pageError);
}

static HAL_StatusTypeDef ProgramAppFromW25q(uint32_t length)
{
    uint8_t buffer[COPY_BUFFER_SIZE];
    uint32_t offset = 0U;
    while (offset < length)
    {
        uint32_t count = (length - offset > sizeof(buffer)) ? sizeof(buffer) : length - offset;
        uint32_t i;
        if (W25Q64_Read(W25Q_IMAGE_BASE + offset, buffer, count) != HAL_OK)
        {
            return HAL_ERROR;
        }
        for (i = 0U; i < count; i += 2U)
        {
            uint16_t halfword = buffer[i];
            if (i + 1U < count)
            {
                halfword |= (uint16_t)buffer[i + 1U] << 8;
            }
            else if ((offset + i + 1U) == length)
            {
                halfword |= 0xFF00U;
            }
            if (HAL_FLASH_Program(FLASH_TYPEPROGRAM_HALFWORD, APP_BASE + offset + i,
                                  halfword) != HAL_OK)
            {
                return HAL_ERROR;
            }
        }
        offset += count;
    }
    return HAL_OK;
}

static uint32_t CalculateAppCrc(uint32_t length)
{
    return Crc32Update(0xFFFFFFFFUL, (const uint8_t *)APP_BASE, length) ^ 0xFFFFFFFFUL;
}

BootloaderUpdateResult BootloaderUpdate_ProcessPending(void)
{
    uint32_t length = 0U;
    uint32_t expectedCrc = 0U;
    uint32_t actualCrc = 0U;
    uint32_t stagedMsp;
    uint32_t stagedReset;
    uint8_t vectors[8];
    HAL_StatusTypeDef status;

    /* A valid RECEIVING record means transfer was interrupted; App is untouched. */
    {
        uint8_t stateRecord[EEPROM_RECORD_SIZE];
        if (AT24C02_Read(EEPROM_ADDR, stateRecord, sizeof(stateRecord)) != HAL_OK)
        {
            return BOOT_UPDATE_FAILED;
        }
        if (stateRecord[EEPROM_STATE_OFFSET] != OTA_EEPROM_STATE_PENDING)
        {
            return BOOT_UPDATE_NONE;
        }
    }
    if (ReadPendingRecord(&length, &expectedCrc) == 0U || W25Q64_Init() != HAL_OK)
    {
        return BOOT_UPDATE_FAILED;
    }
    if (W25Q64_Read(W25Q_IMAGE_BASE, vectors, sizeof(vectors)) != HAL_OK)
    {
        return BOOT_UPDATE_FAILED;
    }
    stagedMsp = ReadLe32(vectors);
    stagedReset = ReadLe32(&vectors[4]);
    if (IsVectorValid(stagedMsp, stagedReset) == 0U ||
        CalculateW25qCrc(length, &actualCrc) != HAL_OK || actualCrc != expectedCrc)
    {
        return BOOT_UPDATE_FAILED;
    }

    if (HAL_FLASH_Unlock() != HAL_OK)
    {
        return BOOT_UPDATE_FAILED;
    }
    status = EraseApp();
    if (status == HAL_OK)
    {
        status = ProgramAppFromW25q(length);
    }
    if (status == HAL_OK && CalculateAppCrc(length) != expectedCrc)
    {
        status = HAL_ERROR;
    }
    if (status == HAL_OK &&
        IsVectorValid(*(volatile const uint32_t *)APP_BASE,
                      *(volatile const uint32_t *)(APP_BASE + 4U)) == 0U)
    {
        status = HAL_ERROR;
    }
    (void)HAL_FLASH_Lock();
    if (status != HAL_OK)
    {
        return BOOT_UPDATE_FAILED;
    }

    /* Clear the transaction marker only after full readback and vector checks. */
    if (AT24C02_SetUpdateState(OTA_EEPROM_STATE_EMPTY, OTA_SOURCE_NONE,
                               0U, 0U) != HAL_OK)
    {
        return BOOT_UPDATE_FAILED;
    }
    return BOOT_UPDATE_DONE;
}

