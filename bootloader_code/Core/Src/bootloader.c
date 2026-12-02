/* Minimal STM32F103ZE Bootloader: validate App vectors and jump to the App. */
#include "bootloader.h"
#include "bootloader_platform.h"
#include "bootloader_update.h"

/* Keep these values in sync with the App linker's scatter file. */
#define APP_FLASH_BASE_ADDRESS       (0x08008000UL)
#define APP_FLASH_END_ADDRESS        (0x08080000UL) /* Exclusive: 512 KiB total */
#define SRAM_BASE_ADDRESS            (0x20000000UL)
#define SRAM_END_ADDRESS             (0x20010000UL) /* 64 KiB */

typedef void (*AppEntryPoint)(void);

static uint8_t Bootloader_IsAppVectorValid(uint32_t *initialMsp,
                                           uint32_t *resetHandler)
{
    uint32_t msp = *(volatile const uint32_t *)(APP_FLASH_BASE_ADDRESS);
    uint32_t reset = *(volatile const uint32_t *)(APP_FLASH_BASE_ADDRESS + 4U);
    uint32_t resetAddress = reset & ~1UL;

    /* The initial stack must be 8-byte aligned and inside SRAM. */
    if ((msp <= SRAM_BASE_ADDRESS) || (msp > SRAM_END_ADDRESS) ||
        ((msp & 0x7UL) != 0UL))
    {
        return 0U;
    }

    /* A Cortex-M reset vector is a Thumb address inside the App region. */
    if (((reset & 1UL) == 0UL) ||
        (resetAddress < APP_FLASH_BASE_ADDRESS) ||
        (resetAddress >= APP_FLASH_END_ADDRESS))
    {
        return 0U;
    }

    *initialMsp = msp;
    *resetHandler = reset;
    return 1U;
}

static void Bootloader_PrepareForApp(void)
{
    __disable_irq();

    /* Stop the Bootloader tick before entering the App reset sequence. */
    SysTick->CTRL = 0U;
    SysTick->LOAD = 0U;
    SysTick->VAL = 0U;

    /* App startup and interrupt handlers must use the App vector table. */
    SCB->VTOR = APP_FLASH_BASE_ADDRESS;
    __DSB();
    __ISB();
}

static void Bootloader_JumpToApp(uint32_t initialMsp, uint32_t resetHandler)
{
    AppEntryPoint appResetHandler = (AppEntryPoint)resetHandler;

    Bootloader_PrepareForApp();

    /* Initialize the App stack before calling its reset handler. */
    __set_MSP(initialMsp);
    __DSB();
    __ISB();

    /* Match the interrupt-enabled reset state expected by the App startup. */
    __enable_irq();
    appResetHandler();

    /* The App reset handler is expected to run forever. */
    while (1)
    {
        __WFI();
    }
}

void Bootloader_Run(void)
{
    uint32_t appMsp;
    uint32_t appResetHandler;
    BootloaderUpdateResult updateResult;

    BootloaderPlatform_Init();
    updateResult = BootloaderUpdate_ProcessPending();

    /* Do not run a possibly erased App if a pending update cannot finish. */
    if (updateResult == BOOT_UPDATE_FAILED)
    {
        while (1)
        {
            __WFI();
        }
    }

    if (Bootloader_IsAppVectorValid(&appMsp, &appResetHandler) != 0U)
    {
        Bootloader_JumpToApp(appMsp, appResetHandler);
    }

    /* Invalid or blank App: stay here for debugger inspection. */
    while (1)
    {
        __WFI();
    }
}
