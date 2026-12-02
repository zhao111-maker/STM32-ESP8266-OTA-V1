#ifndef BOOTLOADER_UPDATE_H
#define BOOTLOADER_UPDATE_H

#include "stm32f1xx_hal.h"

typedef enum
{
    BOOT_UPDATE_NONE = 0U,
    BOOT_UPDATE_DONE,
    BOOT_UPDATE_FAILED
} BootloaderUpdateResult;

/* If EEPROM says PENDING, verify W25Q image and install it in internal Flash. */
BootloaderUpdateResult BootloaderUpdate_ProcessPending(void);

#endif
