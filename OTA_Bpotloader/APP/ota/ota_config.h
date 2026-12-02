#ifndef OTA_CONFIG_H
#define OTA_CONFIG_H

/*
 * Shared App/Bootloader OTA layout.
 * The App linker region is 0x08008000..0x0807FFFF (480 KiB).
 */
#define OTA_APP_MAX_SIZE             (0x78000UL)
#define OTA_W25Q64_CAPACITY          (0x800000UL)
#define OTA_W25Q64_IMAGE_OFFSET      (0x000000UL)

#define OTA_UART_BAUDRATE            (115200UL)
#define OTA_START_MAGIC              "START"
#define OTA_START_MAGIC_SIZE         (5U)
#define OTA_START_HEADER_SIZE        (13U)
#define OTA_DATA_BUFFER_SIZE         (1024U)
#define OTA_UART_DMA_BUFFER_SIZE     (1024U)
#define OTA_WIFI_DMA_BUFFER_SIZE     (1024U)
#define OTA_PAGE_SIZE                (256U)
#define OTA_WIFI_TCP_PORT             (5000U)
#define OTA_WIFI_UART_BAUDRATE        (115200UL)

/* AT24C02 7-bit address is 0x50; HAL expects the address shifted left once. */
#define OTA_EEPROM_HAL_ADDRESS       (0x50U << 1)
#define OTA_EEPROM_STATE_ADDRESS     (0x00U)
#define OTA_EEPROM_PAGE_SIZE         (8U)
#define OTA_EEPROM_RECORD_SIZE       (20U)
#define OTA_EEPROM_MAGIC             (0x4F544131UL) /* "OTA1" */
#define OTA_EEPROM_VERSION           (2U)

/* V2 record: magic[0..3], version[4], commit state[5], source[6],
 * reserved[7], image length[8..11], image CRC32[12..15], record CRC32[16..19]. */
#define OTA_EEPROM_VERSION_OFFSET    (4U)
#define OTA_EEPROM_STATE_OFFSET      (5U)
#define OTA_EEPROM_SOURCE_OFFSET     (6U)
#define OTA_EEPROM_LENGTH_OFFSET     (8U)
#define OTA_EEPROM_IMAGE_CRC_OFFSET  (12U)
#define OTA_EEPROM_RECORD_CRC_OFFSET (16U)

typedef enum
{
    OTA_EEPROM_STATE_EMPTY = 0x00U,
    OTA_EEPROM_STATE_RECEIVING = 0x5AU,
    OTA_EEPROM_STATE_PENDING = 0xA5U
} OTA_EepromState;

typedef enum
{
    OTA_SOURCE_NONE = 0U,
    OTA_SOURCE_UART = 1U,
    OTA_SOURCE_WIFI = 2U
} OTA_Source;

#endif
