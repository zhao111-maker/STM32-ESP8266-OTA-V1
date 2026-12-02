#ifndef BOOTLOADER_H
#define BOOTLOADER_H

#include "stm32f1xx.h"

/* Validate the App vector table, then transfer control to its reset handler. */
void Bootloader_Run(void);

#endif /* BOOTLOADER_H */
