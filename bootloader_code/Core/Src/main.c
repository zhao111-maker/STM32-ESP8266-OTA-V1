/* Bootloader entry point. Boot policy and App handoff live in bootloader.c. */
#include "bootloader.h"

int main(void)
{
    Bootloader_Run();

    /* Bootloader_Run only returns if a future implementation changes it. */
    while (1)
    {
        __WFI();
    }
}
