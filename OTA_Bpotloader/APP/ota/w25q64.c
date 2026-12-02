#include "w25q64.h"
#include "ota_config.h"
#include "spi.h"

#define W25Q64_CMD_READ_ID       0x9FU
#define W25Q64_CMD_READ_DATA     0x03U
#define W25Q64_CMD_PAGE_PROGRAM  0x02U
#define W25Q64_CMD_WRITE_ENABLE  0x06U
#define W25Q64_CMD_READ_STATUS1  0x05U
#define W25Q64_CMD_SECTOR_ERASE  0x20U
#define W25Q64_SECTOR_SIZE       4096UL
#define W25Q64_TIMEOUT_MS        5000U

static void W25Q64_Select(void)
{
    HAL_GPIO_WritePin(GPIOA, GPIO_PIN_4, GPIO_PIN_RESET);
}

static void W25Q64_Deselect(void)
{
    HAL_GPIO_WritePin(GPIOA, GPIO_PIN_4, GPIO_PIN_SET);
}

static HAL_StatusTypeDef W25Q64_WaitReady(uint32_t timeout)
{
    uint32_t start = HAL_GetTick();
    uint8_t command = W25Q64_CMD_READ_STATUS1;
    uint8_t status = 0x01U;

    while ((status & 0x01U) != 0U)
    {
        W25Q64_Select();
        if (HAL_SPI_Transmit(&hspi1, &command, 1U, timeout) != HAL_OK ||
            HAL_SPI_Receive(&hspi1, &status, 1U, timeout) != HAL_OK)
        {
            W25Q64_Deselect();
            return HAL_ERROR;
        }
        W25Q64_Deselect();

        if ((HAL_GetTick() - start) >= timeout)
        {
            return HAL_TIMEOUT;
        }
    }
    return HAL_OK;
}

static HAL_StatusTypeDef W25Q64_WriteEnable(void)
{
    uint8_t command = W25Q64_CMD_WRITE_ENABLE;
    HAL_StatusTypeDef status;

    W25Q64_Select();
    status = HAL_SPI_Transmit(&hspi1, &command, 1U, 100U);
    W25Q64_Deselect();
    return status;
}

static HAL_StatusTypeDef W25Q64_SendAddress(uint8_t command, uint32_t address)
{
    uint8_t header[4];
    header[0] = command;
    header[1] = (uint8_t)(address >> 16);
    header[2] = (uint8_t)(address >> 8);
    header[3] = (uint8_t)address;
    return HAL_SPI_Transmit(&hspi1, header, sizeof(header), 100U);
}

HAL_StatusTypeDef W25Q64_Init(void)
{
    uint8_t command = W25Q64_CMD_READ_ID;
    uint8_t id[3] = {0U, 0U, 0U};
    HAL_StatusTypeDef status;

    W25Q64_Deselect();
    W25Q64_Select();
    status = HAL_SPI_Transmit(&hspi1, &command, 1U, 100U);
    if (status == HAL_OK)
    {
        status = HAL_SPI_Receive(&hspi1, id, sizeof(id), 100U);
    }
    W25Q64_Deselect();

    /* W25Q64JV is expected to report manufacturer 0xEF and capacity 0x17. */
    if (status != HAL_OK || id[0] != 0xEFU || id[2] != 0x17U)
    {
        return HAL_ERROR;
    }
    return HAL_OK;
}

HAL_StatusTypeDef W25Q64_EraseRange(uint32_t address, uint32_t length)
{
    uint32_t firstSector;
    uint32_t lastSector;
    uint32_t sector;

    if (length == 0U || address >= OTA_W25Q64_CAPACITY ||
        length > (OTA_W25Q64_CAPACITY - address))
    {
        return HAL_ERROR;
    }

    firstSector = address / W25Q64_SECTOR_SIZE;
    lastSector = (address + length - 1U) / W25Q64_SECTOR_SIZE;
    for (sector = firstSector; sector <= lastSector; ++sector)
    {
        HAL_StatusTypeDef status = W25Q64_WriteEnable();
        if (status != HAL_OK)
        {
            return status;
        }

        W25Q64_Select();
        status = W25Q64_SendAddress(W25Q64_CMD_SECTOR_ERASE,
                                    sector * W25Q64_SECTOR_SIZE);
        W25Q64_Deselect();
        if (status != HAL_OK || W25Q64_WaitReady(W25Q64_TIMEOUT_MS) != HAL_OK)
        {
            return HAL_ERROR;
        }
    }
    return HAL_OK;
}

HAL_StatusTypeDef W25Q64_Write(uint32_t address, const uint8_t *data, uint32_t length)
{
    uint32_t offset = 0U;

    if (data == NULL || length == 0U || address >= OTA_W25Q64_CAPACITY ||
        length > (OTA_W25Q64_CAPACITY - address))
    {
        return HAL_ERROR;
    }

    while (offset < length)
    {
        uint32_t currentAddress = address + offset;
        uint32_t pageRemaining = OTA_PAGE_SIZE - (currentAddress % OTA_PAGE_SIZE);
        uint32_t chunk = (length - offset < pageRemaining) ? (length - offset) : pageRemaining;
        HAL_StatusTypeDef status = W25Q64_WriteEnable();
        if (status != HAL_OK)
        {
            return status;
        }

        W25Q64_Select();
        status = W25Q64_SendAddress(W25Q64_CMD_PAGE_PROGRAM, currentAddress);
        if (status == HAL_OK)
        {
            status = HAL_SPI_Transmit(&hspi1, (uint8_t *)&data[offset], chunk, 1000U);
        }
        W25Q64_Deselect();
        if (status != HAL_OK || W25Q64_WaitReady(1000U) != HAL_OK)
        {
            return HAL_ERROR;
        }
        offset += chunk;
    }
    return HAL_OK;
}

HAL_StatusTypeDef W25Q64_Read(uint32_t address, uint8_t *data, uint32_t length)
{
    HAL_StatusTypeDef status;
    uint32_t offset = 0U;

    if (data == NULL || length == 0U || address >= OTA_W25Q64_CAPACITY ||
        length > (OTA_W25Q64_CAPACITY - address))
    {
        return HAL_ERROR;
    }

    W25Q64_Select();
    status = W25Q64_SendAddress(W25Q64_CMD_READ_DATA, address);
    while (status == HAL_OK && offset < length)
    {
        uint16_t chunk = (uint16_t)(((length - offset) > 256U) ? 256U : (length - offset));
        status = HAL_SPI_Receive(&hspi1, &data[offset], chunk, 1000U);
        offset += chunk;
    }
    W25Q64_Deselect();
    return status;
}
