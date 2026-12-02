#include "ota.h"
#include "ota_transport.h"
#include "wifi_ota.h"
#include "usart.h"
#include "spi.h"
#include "w25q64.h"
#include "at24c02.h"
#include <string.h>

typedef enum
{
    OTA_STATE_WAIT_START = 0,
    OTA_STATE_RECEIVING
} OTA_State;

static uint8_t startHeader[OTA_START_HEADER_SIZE];
static uint8_t startHeaderIndex;
static uint8_t magicIndex;
static uint8_t pageBuffer[OTA_PAGE_SIZE];
static uint16_t pageBufferLength;
static uint32_t imageLength;
static uint32_t imageExpectedCrc;
static uint32_t imageReceived;
static uint32_t imageCrcState;
static uint8_t flashReady;
static OTA_State otaState = OTA_STATE_WAIT_START;
static OTA_Source parserSource = OTA_SOURCE_NONE;
static OTA_Source activeSource = OTA_SOURCE_NONE;

static uint32_t OTA_ReadLe32(const uint8_t *data)
{
    return (uint32_t)data[0] | ((uint32_t)data[1] << 8) |
           ((uint32_t)data[2] << 16) | ((uint32_t)data[3] << 24);
}

static uint32_t OTA_Crc32Update(uint32_t crc, uint8_t value)
{
    uint8_t bit;
    crc ^= value;
    for (bit = 0U; bit < 8U; ++bit)
    {
        crc = (crc >> 1) ^ ((crc & 1U) ? 0xEDB88320UL : 0U);
    }
    return crc;
}

static HAL_StatusTypeDef OTA_SendText(OTA_Source source, const char *text)
{
    uint16_t length = (uint16_t)strlen(text);
    if (source == OTA_SOURCE_WIFI)
    {
        return WIFI_SendTcp((const uint8_t *)text, length);
    }
    return HAL_UART_Transmit(&huart1, (uint8_t *)text, length, 1000U);
}

static void OTA_ReportEepromError(OTA_Source source)
{
    switch (AT24C02_GetLastError())
    {
        case AT24C02_ERROR_ARGUMENT:
            (void)OTA_SendText(source, "ERR,EEPROM,ARG\n");
            break;
        case AT24C02_ERROR_WRITE:
            (void)OTA_SendText(source, "ERR,EEPROM,WRITE\n");
            break;
        case AT24C02_ERROR_READY:
            (void)OTA_SendText(source, "ERR,EEPROM,READY\n");
            break;
        case AT24C02_ERROR_READ:
            (void)OTA_SendText(source, "ERR,EEPROM,READ\n");
            break;
        case AT24C02_ERROR_VERIFY:
            (void)OTA_SendText(source, "ERR,EEPROM,VERIFY\n");
            break;
        default:
            (void)OTA_SendText(source, "ERR,EEPROM,UNKNOWN\n");
            break;
    }
}

static void OTA_ResetStartParser(void)
{
    startHeaderIndex = 0U;
    magicIndex = 0U;
    parserSource = OTA_SOURCE_NONE;
}

static void OTA_Abort(const char *message)
{
    OTA_Source source = (activeSource != OTA_SOURCE_NONE) ? activeSource : parserSource;
    otaState = OTA_STATE_WAIT_START;
    activeSource = OTA_SOURCE_NONE;
    imageReceived = 0U;
    pageBufferLength = 0U;
    (void)AT24C02_SetUpdateState(OTA_EEPROM_STATE_EMPTY, OTA_SOURCE_NONE, 0U, 0U);
    if (source != OTA_SOURCE_NONE)
    {
        (void)OTA_SendText(source, message);
    }
    OTA_ResetStartParser();
}

static void OTA_FinishImage(void)
{
    uint32_t finalCrc = imageCrcState ^ 0xFFFFFFFFUL;

    if (pageBufferLength != 0U &&
        W25Q64_Write(OTA_W25Q64_IMAGE_OFFSET + imageReceived - pageBufferLength,
                     pageBuffer, pageBufferLength) != HAL_OK)
    {
        OTA_Abort("ERR,FLASH\n");
        return;
    }
    pageBufferLength = 0U;

    if (finalCrc != imageExpectedCrc)
    {
        OTA_Abort("ERR,CRC\n");
        return;
    }
    if (AT24C02_SetUpdateState(OTA_EEPROM_STATE_PENDING, activeSource,
                               imageLength, imageExpectedCrc) != HAL_OK)
    {
        OTA_ReportEepromError(activeSource);
        OTA_Abort("ERR,EEPROM\n");
        return;
    }

    (void)OTA_SendText(activeSource, "DONE\n");
    HAL_Delay(100U);
    NVIC_SystemReset();
}

static void OTA_StartImage(void)
{
    OTA_Source source = parserSource;
    imageLength = OTA_ReadLe32(&startHeader[OTA_START_MAGIC_SIZE]);
    imageExpectedCrc = OTA_ReadLe32(&startHeader[OTA_START_MAGIC_SIZE + 4U]);

    if (source == OTA_SOURCE_NONE || flashReady == 0U)
    {
        (void)OTA_SendText(source, "ERR,FLASH\n");
        OTA_ResetStartParser();
        return;
    }
    if (imageLength == 0U || imageLength > OTA_APP_MAX_SIZE)
    {
        (void)OTA_SendText(source, "ERR,LENGTH\n");
        OTA_ResetStartParser();
        return;
    }

    (void)OTA_SendText(source, "BUSY,EEPROM\n");
    if (AT24C02_SetUpdateState(OTA_EEPROM_STATE_RECEIVING, source,
                               imageLength, imageExpectedCrc) != HAL_OK)
    {
        OTA_ReportEepromError(source);
        OTA_ResetStartParser();
        return;
    }

    (void)OTA_SendText(source, "BUSY,ERASE\n");
    if (W25Q64_EraseRange(OTA_W25Q64_IMAGE_OFFSET, imageLength) != HAL_OK)
    {
        activeSource = source;
        OTA_Abort("ERR,ERASE\n");
        return;
    }

    imageReceived = 0U;
    imageCrcState = 0xFFFFFFFFUL;
    pageBufferLength = 0U;
    activeSource = source;
    otaState = OTA_STATE_RECEIVING;
    OTA_ResetStartParser();
    (void)OTA_SendText(activeSource, "READY\n");
}

static void OTA_HandleStartByte(OTA_Source source, uint8_t value)
{
    static const uint8_t magic[] = OTA_START_MAGIC;

    if (startHeaderIndex == 0U)
    {
        if (value >= (uint8_t)'a' && value <= (uint8_t)'z')
        {
            value = (uint8_t)(value - ((uint8_t)'a' - (uint8_t)'A'));
        }
        if (magicIndex != 0U && parserSource != source)
        {
            return;
        }
        if (value == magic[magicIndex])
        {
            parserSource = source;
            startHeader[magicIndex] = value;
            ++magicIndex;
            if (magicIndex == OTA_START_MAGIC_SIZE)
            {
                startHeaderIndex = OTA_START_MAGIC_SIZE;
                magicIndex = 0U;
            }
        }
        else
        {
            magicIndex = (value == magic[0]) ? 1U : 0U;
            parserSource = (magicIndex != 0U) ? source : OTA_SOURCE_NONE;
            if (magicIndex != 0U)
            {
                startHeader[0] = value;
            }
        }
        return;
    }

    if (parserSource != source)
    {
        return;
    }
    startHeader[startHeaderIndex++] = value;
    if (startHeaderIndex == OTA_START_HEADER_SIZE)
    {
        OTA_StartImage();
    }
}

static void OTA_ProcessImageByte(uint8_t value)
{
    pageBuffer[pageBufferLength++] = value;
    imageCrcState = OTA_Crc32Update(imageCrcState, value);
    ++imageReceived;

    if (pageBufferLength == OTA_PAGE_SIZE)
    {
        uint32_t address = OTA_W25Q64_IMAGE_OFFSET + imageReceived - pageBufferLength;
        if (W25Q64_Write(address, pageBuffer, pageBufferLength) != HAL_OK)
        {
            OTA_Abort("ERR,FLASH\n");
            return;
        }
        pageBufferLength = 0U;
    }
    if (imageReceived == imageLength)
    {
        OTA_FinishImage();
    }
}

void OTA_Init(void)
{
    uint8_t data[64];
    uint16_t count;

    otaState = OTA_STATE_WAIT_START;
    activeSource = OTA_SOURCE_NONE;
    pageBufferLength = 0U;
    OTA_ResetStartParser();
    flashReady = (W25Q64_Init() == HAL_OK) ? 1U : 0U;
    if (OTA_TransportInit() != HAL_OK)
    {
        Error_Handler();
    }
    (void)WIFI_Init();
    while (OTA_TransportRead(&huart1, data, sizeof(data), &count) == HAL_OK && count != 0U)
    {
        /* Discard bytes received during the ESP8266 join and server setup. */
    }
    (void)HAL_UART_Transmit(&huart1,
        (uint8_t *)(flashReady ? "OTA READY\n" : "OTA NOFLASH\n"),
        (uint16_t)(flashReady ? sizeof("OTA READY\n") - 1U : sizeof("OTA NOFLASH\n") - 1U),
        1000U);
}

void OTA_ReceiveByte(OTA_Source source, uint8_t value)
{
    if (source == OTA_SOURCE_NONE)
    {
        return;
    }
    if (otaState == OTA_STATE_RECEIVING)
    {
        if (source == activeSource)
        {
            OTA_ProcessImageByte(value);
        }
        return;
    }
    OTA_HandleStartByte(source, value);
}

void OTA_ReceiveError(OTA_Source source)
{
    if ((otaState == OTA_STATE_RECEIVING && activeSource == source) ||
        (otaState == OTA_STATE_WAIT_START && parserSource == source))
    {
        OTA_Abort("ERR,RX_OVERFLOW\n");
    }
}

void OTA_Process(void)
{
    uint8_t data[64];
    uint16_t count;
    uint16_t i;

    if (OTA_TransportRead(&huart1, data, sizeof(data), &count) != HAL_OK)
    {
        OTA_TransportReset(&huart1);
        OTA_ReceiveError(OTA_SOURCE_UART);
        return;
    }
    for (i = 0U; i < count; ++i)
    {
        OTA_ReceiveByte(OTA_SOURCE_UART, data[i]);
    }

    WIFI_Process();
}
