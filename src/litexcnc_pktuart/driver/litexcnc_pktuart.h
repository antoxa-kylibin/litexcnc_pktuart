#ifndef __INCLUDE_LITEXCNC_PKTUART_H__
#define __INCLUDE_LITEXCNC_PKTUART_H__

#include <litexcnc.h>

#define LITEXCNC_PKTUART_NAME "litexcnc_pktuart"
#define LITEXCNC_PKTUART_VERSION_MAJOR 1
#define LITEXCNC_PKTUART_VERSION_MINOR 0
#define LITEXCNC_PKTUART_VERSION_PATCH 0

#define PKTUART_MAX_CHANNELS 4
#define PKTUART_MAX_PACKET   16

int comp_id;

/* HAL пины одного канала */
typedef struct {
    struct {
        hal_u32_t  *send_length;
        hal_u32_t  *send_data[PKTUART_MAX_PACKET];
        hal_u32_t  *recv_length;
        hal_u32_t  *recv_data[PKTUART_MAX_PACKET];
        hal_bit_t  *busy;
        hal_bit_t  *error;
        /* НОВОЕ: runtime baudrate.
           IN-пины ниже — "желаемые" (pending) значения, драйвер их
           просто ретранслирует в железо каждый цикл; сами по себе они
           ни на что не влияют, пока не поднят baud-apply. Прошивка
           защёлкивает их в активные значения только в состоянии IDLE
           (см. firmware/pktuart.py).
           OUT-пины — эхо реально активных значений в PHY прямо сейчас,
           используются для подтверждения, что запрошенный конфиг
           действительно применился (echo-валидация). */
        hal_u32_t  *baud_tuning_word;          /* IN  — желаемое значение */
        hal_u32_t  *baud_silence_ticks;        /* IN  — желаемое значение */
        hal_bit_t  *baud_apply;                /* IN  — триггер применения */
        hal_u32_t  *baud_tuning_word_active;   /* OUT — эхо активного значения */
        hal_u32_t  *baud_silence_ticks_active; /* OUT — эхо активного значения */
        hal_bit_t  *baud_applied;              /* OUT — вычисляется драйвером:
                                                    pending == active */

        /* НОВОЕ: runtime parity — тот же паттерн, что и baud выше, но
           независимый триггер apply (можно менять baud и parity по
           отдельности). Кодировка parity_mode: 0=None, 1=Even, 2=Odd,
           3=Mark, 4=Space (см. константы PARITY_* в firmware/pktuart.py). */
        hal_u32_t  *parity_mode;               /* IN  — желаемый режим */
        hal_bit_t  *parity_apply;              /* IN  — триггер применения */
        hal_u32_t  *parity_mode_active;        /* OUT — эхо активного режима */
        hal_bit_t  *parity_applied;            /* OUT — pending == active */
        hal_bit_t  *parity_error;              /* OUT — бит 2 статуса: не
                                                    совпал принятый бит
                                                    чётности с ожидаемым */
    } pin;
} litexcnc_pktuart_channel_t;

/* Структура всего модуля */
typedef struct {
    int num_channels;
    int max_packet_size;
    litexcnc_pktuart_channel_t channels[PKTUART_MAX_CHANNELS];
} litexcnc_pktuart_t;

int rtapi_app_main(void);
void rtapi_app_exit(void);

size_t litexcnc_pktuart_init(
    litexcnc_module_instance_t **instance,
    litexcnc_t *litexcnc,
    uint8_t **config
);

size_t required_write_buffer(void *instance);
size_t required_read_buffer(void *instance);
int litexcnc_pktuart_prepare_write(void *instance, uint8_t **data, int period);
int litexcnc_pktuart_process_read(void *instance, uint8_t **data, int period);

#endif
