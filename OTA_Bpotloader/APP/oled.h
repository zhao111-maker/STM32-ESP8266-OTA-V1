
#ifndef __OLED_H
#define __OLED_H

#ifdef __cplusplus
extern "C" {
#endif

#include "main.h"
#include <stdint.h>

/*==========================================================
 * OLED 硬件参数
 *==========================================================*/

#define OLED_WIDTH             128U
#define OLED_HEIGHT            64U

#define OLED_PAGE_COUNT        (OLED_HEIGHT / 8U)

/* SSD1306 默认 7-bit 地址为 0x3C
 * STM32 HAL 使用左移一位后的地址
 */
#define OLED_I2C_ADDRESS       (0x3CU << 1)

/*==========================================================
 * OLED 函数接口
 *==========================================================*/

/**
 * @brief  初始化 OLED
 * @param  hi2c: I2C 句柄
 * @retval HAL_OK: 成功
 *         HAL_ERROR: 失败
 */
HAL_StatusTypeDef OLED_Init(I2C_HandleTypeDef *hi2c);

/**
 * @brief  清空 OLED 显存
 */
void OLED_Clear(void);

/**
 * @brief  刷新 OLED 显示
 */
HAL_StatusTypeDef OLED_Refresh(void);

/**
 * @brief  显示单个 ASCII 字符
 * @param  x: 横坐标，范围 0~127
 * @param  page: 页坐标，范围 0~7
 * @param  chr: ASCII 字符
 */
void OLED_ShowChar(uint8_t x, uint8_t page, char chr);

/**
 * @brief  显示字符串
 * @param  x: 横坐标
 * @param  page: 页坐标
 * @param  str: 字符串指针
 */
void OLED_ShowString(uint8_t x, uint8_t page, const char *str);

/**
 * @brief  显示整数
 * @param  x: 横坐标
 * @param  page: 页坐标
 * @param  number: 待显示数字
 */
void OLED_ShowNumber(uint8_t x, uint8_t page, uint32_t number);

/**
 * @brief  设置显示位置
 */
void OLED_SetCursor(uint8_t x, uint8_t page);

#ifdef __cplusplus
}
#endif

#endif
