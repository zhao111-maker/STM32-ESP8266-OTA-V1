#ifndef OTA_H
#define OTA_H

#include "main.h"
#include "ota_config.h"

void OTA_Init(void);
void OTA_Process(void);
void OTA_ReceiveByte(OTA_Source source, uint8_t value);
void OTA_ReceiveError(OTA_Source source);

#endif
