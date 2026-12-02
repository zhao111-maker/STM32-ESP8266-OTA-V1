#include "wifi_ota.h"
#include "ota_transport.h"
#include "ota.h"
#include "ota_config.h"
#include "wifi_config.h"
#include "usart.h"
#include <stdio.h>
#include <string.h>

#define WIFI_AT_BUFFER_SIZE (96U)

static uint8_t wifiReady;
static uint8_t currentLink = 0xFFU;
static uint32_t payloadRemaining;
static char ipdHeader[WIFI_AT_BUFFER_SIZE];
static uint16_t ipdHeaderLength;
static uint8_t collectingHeader;

static void WIFI_Log(const char *text)
{
    (void)HAL_UART_Transmit(&huart1, (uint8_t *)text, (uint16_t)strlen(text), 1000U);
}

static uint8_t WIFI_IsConfigured(void)
{
    return (strcmp(WIFI_SSID, "YOUR_WIFI_SSID") != 0 &&
            strcmp(WIFI_PASSWORD, "YOUR_WIFI_PASSWORD") != 0 &&
            WIFI_SSID[0] != '\0') ? 1U : 0U;
}

static uint8_t WIFI_Contains(const char *buffer, const char *text)
{
    return (strstr(buffer, text) != NULL) ? 1U : 0U;
}

static HAL_StatusTypeDef WIFI_WaitResponse(const char *expected,
                                           uint32_t timeoutMs,
                                           char *response,
                                           uint16_t responseSize)
{
    uint32_t startTick = HAL_GetTick();
    uint16_t used = 0U;
    uint8_t chunk[32];

    if (response == NULL || responseSize < 2U)
    {
        return HAL_ERROR;
    }
    response[0] = '\0';
    while ((HAL_GetTick() - startTick) < timeoutMs)
    {
        uint16_t count = 0U;
        uint16_t i;
        if (OTA_TransportRead(&huart3, chunk, sizeof(chunk), &count) != HAL_OK)
        {
            return HAL_ERROR;
        }
        for (i = 0U; i < count; ++i)
        {
            if (used < (uint16_t)(responseSize - 1U))
            {
                response[used++] = (char)chunk[i];
                response[used] = '\0';
            }
            else
            {
                memmove(response, &response[1], responseSize - 2U);
                response[responseSize - 2U] = (char)chunk[i];
                response[responseSize - 1U] = '\0';
            }
        }
        if (WIFI_Contains(response, expected) != 0U)
        {
            return HAL_OK;
        }
        if (WIFI_Contains(response, "ERROR") != 0U ||
            WIFI_Contains(response, "FAIL") != 0U)
        {
            return HAL_ERROR;
        }
        HAL_Delay(1U);
    }
    return HAL_TIMEOUT;
}

static HAL_StatusTypeDef WIFI_Command(const char *command,
                                      const char *expected,
                                      uint32_t timeoutMs,
                                      char *response,
                                      uint16_t responseSize)
{
    if (HAL_UART_Transmit(&huart3, (uint8_t *)command,
                          (uint16_t)strlen(command), 1000U) != HAL_OK)
    {
        return HAL_ERROR;
    }
    return WIFI_WaitResponse(expected, timeoutMs, response, responseSize);
}

static HAL_StatusTypeDef WIFI_SetupGPIO(void)
{
    GPIO_InitTypeDef gpio = {0};
    __HAL_RCC_GPIOG_CLK_ENABLE();
    gpio.Pin = GPIO_PIN_13 | GPIO_PIN_14;
    gpio.Mode = GPIO_MODE_OUTPUT_PP;
    gpio.Speed = GPIO_SPEED_FREQ_LOW;
    HAL_GPIO_Init(GPIOG, &gpio);
    HAL_GPIO_WritePin(GPIOG, GPIO_PIN_13, GPIO_PIN_SET);
    HAL_GPIO_WritePin(GPIOG, GPIO_PIN_14, GPIO_PIN_SET);
    HAL_Delay(20U);
    HAL_GPIO_WritePin(GPIOG, GPIO_PIN_14, GPIO_PIN_RESET);
    HAL_Delay(100U);
    HAL_GPIO_WritePin(GPIOG, GPIO_PIN_14, GPIO_PIN_SET);
    HAL_Delay(500U);
    return HAL_OK;
}

HAL_StatusTypeDef WIFI_Init(void)
{
    char command[160];
    char response[256];
    HAL_StatusTypeDef status;

    wifiReady = 0U;
    currentLink = 0xFFU;
    payloadRemaining = 0U;
    ipdHeaderLength = 0U;
    collectingHeader = 0U;
    (void)WIFI_SetupGPIO();

    /* Drop ESP8266 boot text (sent at 74880 baud) before matching AT replies. */
    OTA_TransportReset(&huart3);

    if (WIFI_IsConfigured() == 0U)
    {
        WIFI_Log("WiFi not configured; edit APP/ota/wifi_config.h\r\n");
        return HAL_ERROR;
    }

    WIFI_Log("WiFi: joining access point...\r\n");
    status = WIFI_Command("AT\r\n", "OK", 2000U, response, sizeof(response));
    if (status != HAL_OK)
    {
        WIFI_Log("WiFi: no AT response\r\n");
        return status;
    }
    (void)WIFI_Command("ATE0\r\n", "OK", 2000U, response, sizeof(response));
    (void)WIFI_Command("AT+CWMODE=1\r\n", "OK", 2000U, response, sizeof(response));

    (void)snprintf(command, sizeof(command), "AT+CWJAP=\"%s\",\"%s\"\r\n",
                   WIFI_SSID, WIFI_PASSWORD);
    status = WIFI_Command(command, "OK", 20000U, response, sizeof(response));
    if (status != HAL_OK)
    {
        WIFI_Log("WiFi: join failed\r\n");
        return status;
    }
    if (WIFI_Command("AT+CIPMUX=1\r\n", "OK", 2000U,
                     response, sizeof(response)) != HAL_OK)
    {
        return HAL_ERROR;
    }
    (void)snprintf(command, sizeof(command), "AT+CIPSERVER=1,%u\r\n",
                   (unsigned int)OTA_WIFI_TCP_PORT);
    if (WIFI_Command(command, "OK", 3000U, response, sizeof(response)) != HAL_OK)
    {
        WIFI_Log("WiFi: TCP server setup failed\r\n");
        return HAL_ERROR;
    }
    if (WIFI_Command("AT+CIFSR\r\n", "OK", 3000U,
                     response, sizeof(response)) == HAL_OK)
    {
        WIFI_Log("WiFi TCP server ready; module address:\r\n");
        WIFI_Log(response);
        WIFI_Log("\r\n");
    }
    wifiReady = 1U;
    return HAL_OK;
}

uint8_t WIFI_IsReady(void)
{
    return wifiReady;
}

static void WIFI_HandleHeader(void)
{
    unsigned int link;
    unsigned long length;
    if (sscanf(ipdHeader, "+IPD,%u,%lu", &link, &length) == 2 && link < 5U)
    {
        currentLink = (uint8_t)link;
        payloadRemaining = (uint32_t)length;
    }
}

static void WIFI_ConsumeByte(uint8_t value)
{
    if (payloadRemaining != 0U)
    {
        OTA_ReceiveByte(OTA_SOURCE_WIFI, value);
        --payloadRemaining;
        if (payloadRemaining == 0U)
        {
            collectingHeader = 0U;
            ipdHeaderLength = 0U;
        }
        return;
    }

    if (collectingHeader == 0U)
    {
        if (value == (uint8_t)'+')
        {
            collectingHeader = 1U;
            ipdHeaderLength = 0U;
            ipdHeader[ipdHeaderLength++] = '+';
            ipdHeader[ipdHeaderLength] = '\0';
        }
        return;
    }

    if (ipdHeaderLength < (WIFI_AT_BUFFER_SIZE - 1U))
    {
        ipdHeader[ipdHeaderLength++] = (char)value;
        ipdHeader[ipdHeaderLength] = '\0';
    }
    else
    {
        collectingHeader = 0U;
        ipdHeaderLength = 0U;
        return;
    }

    if (value == (uint8_t)':')
    {
        WIFI_HandleHeader();
        if (payloadRemaining == 0U)
        {
            collectingHeader = 0U;
            ipdHeaderLength = 0U;
        }
    }
    else if (value == (uint8_t)'\n')
    {
        collectingHeader = 0U;
        ipdHeaderLength = 0U;
    }
}

void WIFI_Process(void)
{
    uint8_t chunk[64];
    uint16_t count = 0U;
    uint16_t i;

    if (wifiReady == 0U)
    {
        return;
    }
    if (OTA_TransportRead(&huart3, chunk, sizeof(chunk), &count) != HAL_OK)
    {
        OTA_TransportReset(&huart3);
        OTA_ReceiveError(OTA_SOURCE_WIFI);
        return;
    }
    for (i = 0U; i < count; ++i)
    {
        WIFI_ConsumeByte(chunk[i]);
    }
}

HAL_StatusTypeDef WIFI_SendTcp(const uint8_t *data, uint16_t length)
{
    char command[40];
    char response[96];
    int commandLength;

    if (wifiReady == 0U || currentLink == 0xFFU || data == NULL || length == 0U)
    {
        return HAL_ERROR;
    }
    commandLength = snprintf(command, sizeof(command), "AT+CIPSEND=%u,%u\r\n",
                            (unsigned int)currentLink, (unsigned int)length);
    if (commandLength <= 0 || (size_t)commandLength >= sizeof(command) ||
        HAL_UART_Transmit(&huart3, (uint8_t *)command, (uint16_t)commandLength,
                          1000U) != HAL_OK)
    {
        return HAL_ERROR;
    }
    if (WIFI_WaitResponse(">", 3000U, response, sizeof(response)) != HAL_OK)
    {
        return HAL_TIMEOUT;
    }
    if (HAL_UART_Transmit(&huart3, (uint8_t *)data, length, 3000U) != HAL_OK)
    {
        return HAL_ERROR;
    }
    return WIFI_WaitResponse("SEND OK", 5000U, response, sizeof(response));
}
