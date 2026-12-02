#include "ota_transport.h"
#include "ota_config.h"
#include "usart.h"
#include <string.h>

typedef struct
{
    UART_HandleTypeDef *uart;
    uint8_t *buffer;
    uint16_t size;
    volatile uint32_t completedCycles;
    uint32_t consumedBytes;
} OTA_DmaStream;

static uint8_t uart1DmaBuffer[OTA_UART_DMA_BUFFER_SIZE];
static uint8_t uart3DmaBuffer[OTA_WIFI_DMA_BUFFER_SIZE];
static OTA_DmaStream uart1Stream =
{
    &huart1, uart1DmaBuffer, OTA_UART_DMA_BUFFER_SIZE, 0U, 0U
};
static OTA_DmaStream uart3Stream =
{
    &huart3, uart3DmaBuffer, OTA_WIFI_DMA_BUFFER_SIZE, 0U, 0U
};

static OTA_DmaStream *OTA_FindStream(UART_HandleTypeDef *uart)
{
    if (uart == &huart1)
    {
        return &uart1Stream;
    }
    if (uart == &huart3)
    {
        return &uart3Stream;
    }
    return NULL;
}

HAL_StatusTypeDef OTA_TransportInit(void)
{
    memset(uart1DmaBuffer, 0, sizeof(uart1DmaBuffer));
    memset(uart3DmaBuffer, 0, sizeof(uart3DmaBuffer));
    uart1Stream.completedCycles = 0U;
    uart1Stream.consumedBytes = 0U;
    uart3Stream.completedCycles = 0U;
    uart3Stream.consumedBytes = 0U;

    if (HAL_UART_Receive_DMA(&huart1, uart1DmaBuffer,
                             (uint16_t)sizeof(uart1DmaBuffer)) != HAL_OK)
    {
        return HAL_ERROR;
    }
    if (HAL_UART_Receive_DMA(&huart3, uart3DmaBuffer,
                             (uint16_t)sizeof(uart3DmaBuffer)) != HAL_OK)
    {
        return HAL_ERROR;
    }
    return HAL_OK;
}

void OTA_TransportRxCompleteCallback(UART_HandleTypeDef *uart)
{
    OTA_DmaStream *stream = OTA_FindStream(uart);
    if (stream != NULL)
    {
        ++stream->completedCycles;
    }
}

void OTA_TransportReset(UART_HandleTypeDef *uart)
{
    OTA_DmaStream *stream = OTA_FindStream(uart);
    if (stream != NULL)
    {
        uint32_t cycles = stream->completedCycles;
        uint32_t position = stream->size - __HAL_DMA_GET_COUNTER(uart->hdmarx);
        stream->consumedBytes = cycles * stream->size + position;
    }
}

HAL_StatusTypeDef OTA_TransportRead(UART_HandleTypeDef *uart,
                                    uint8_t *data,
                                    uint16_t capacity,
                                    uint16_t *received)
{
    OTA_DmaStream *stream = OTA_FindStream(uart);
    uint32_t cyclesBefore;
    uint32_t cyclesAfter;
    uint32_t produced;
    uint32_t available;
    uint32_t position;
    uint32_t count;
    uint32_t firstCount;

    if (stream == NULL || data == NULL || received == NULL || capacity == 0U)
    {
        return HAL_ERROR;
    }

    do
    {
        cyclesBefore = stream->completedCycles;
        position = stream->size - __HAL_DMA_GET_COUNTER(uart->hdmarx);
        cyclesAfter = stream->completedCycles;
    } while (cyclesBefore != cyclesAfter);

    produced = cyclesBefore * stream->size + position;
    available = produced - stream->consumedBytes;
    if (available > stream->size)
    {
        stream->consumedBytes = produced;
        *received = 0U;
        return HAL_ERROR;
    }

    count = (available < capacity) ? available : capacity;
    firstCount = count;
    if (firstCount > (stream->size - (stream->consumedBytes % stream->size)))
    {
        firstCount = stream->size - (stream->consumedBytes % stream->size);
    }
    if (firstCount != 0U)
    {
        memcpy(data, &stream->buffer[stream->consumedBytes % stream->size], firstCount);
    }
    if (count > firstCount)
    {
        memcpy(&data[firstCount], stream->buffer, count - firstCount);
    }
    stream->consumedBytes += count;
    *received = (uint16_t)count;
    return HAL_OK;
}
