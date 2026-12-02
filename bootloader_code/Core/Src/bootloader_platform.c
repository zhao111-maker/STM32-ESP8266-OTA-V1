/* Hardware initialization required by the EEPROM, W25Q64 and Flash drivers. */
#include "main.h"
#include "i2c.h"
#include "spi.h"
#include "bootloader_platform.h"

static void ConfigureSystemClock(void)
{
    RCC_OscInitTypeDef oscillator = {0};
    RCC_ClkInitTypeDef clocks = {0};

    oscillator.OscillatorType = RCC_OSCILLATORTYPE_HSE;
    oscillator.HSEState = RCC_HSE_ON;
    oscillator.HSEPredivValue = RCC_HSE_PREDIV_DIV1;
    oscillator.HSIState = RCC_HSI_ON;
    oscillator.PLL.PLLState = RCC_PLL_ON;
    oscillator.PLL.PLLSource = RCC_PLLSOURCE_HSE;
    oscillator.PLL.PLLMUL = RCC_PLL_MUL9;
    if (HAL_RCC_OscConfig(&oscillator) != HAL_OK)
    {
        Error_Handler();
    }

    clocks.ClockType = RCC_CLOCKTYPE_HCLK | RCC_CLOCKTYPE_SYSCLK |
                       RCC_CLOCKTYPE_PCLK1 | RCC_CLOCKTYPE_PCLK2;
    clocks.SYSCLKSource = RCC_SYSCLKSOURCE_PLLCLK;
    clocks.AHBCLKDivider = RCC_SYSCLK_DIV1;
    clocks.APB1CLKDivider = RCC_HCLK_DIV2;
    clocks.APB2CLKDivider = RCC_HCLK_DIV1;
    if (HAL_RCC_ClockConfig(&clocks, FLASH_LATENCY_2) != HAL_OK)
    {
        Error_Handler();
    }
}

void BootloaderPlatform_Init(void)
{
    HAL_Init();
    ConfigureSystemClock();
    MX_I2C1_Init();
    MX_SPI1_Init();
}

void Error_Handler(void)
{
    __disable_irq();
    while (1)
    {
        __WFI();
    }
}

/* HAL_Init enables SysTick; provide the strong handler that advances HAL time. */
void SysTick_Handler(void)
{
    HAL_IncTick();
}
