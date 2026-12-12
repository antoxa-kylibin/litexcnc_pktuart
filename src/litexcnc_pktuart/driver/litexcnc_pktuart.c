/********************************************************************
 * litexcnc_pktuart.c — PktUART module for LitexCNC
 * Debug version: детальная трассировка упаковки байт в CSR word,
 * чтобы найти где именно данные обнуляются (подозрение: где-то между
 * send_data[] и реальной записью в железо все байты становятся 0x00)
 ********************************************************************/

#include <stdbool.h>
#include <stdint.h>
#include <endian.h>
#include "hal.h"
#include "rtapi.h"
#include "rtapi_app.h"
#include "rtapi_string.h"
#include "litexcnc_pktuart.h"

#define PKTUART_MODULE_TAG 0x706b755f

static litexcnc_module_registration_t *registration;
static int debug_print_budget = 0;

size_t required_config_buffer(void *inst) {
    return 8;  /* ИСПРАВЛЕНО: firmware объявляет config_size=8
                  (num_channels 4 байта + max_packet_size 4 байта),
                  а не 4 - эта регрессия была корнем ВСЕХ проблем
                  с передачей данных всей сессии! */
}

int register_pktuart_module(void) {
    registration = (litexcnc_module_registration_t *)hal_malloc(
        sizeof(litexcnc_module_registration_t));
    registration->id = PKTUART_MODULE_TAG;
    rtapi_snprintf(registration->name, sizeof(registration->name), "pktuart");
    registration->initialize             = &litexcnc_pktuart_init;
    registration->required_write_buffer  = &required_write_buffer;
    registration->required_read_buffer   = &required_read_buffer;
    registration->required_config_buffer = &required_config_buffer;
    return litexcnc_register_module(registration);
}
EXPORT_SYMBOL_GPL(register_pktuart_module);

int rtapi_app_main(void) {
    LITEXCNC_PRINT_NO_DEVICE(
        "Loading LitexCNC PktUART module v%d.%d.%d\n",
        LITEXCNC_PKTUART_VERSION_MAJOR,
        LITEXCNC_PKTUART_VERSION_MINOR,
        LITEXCNC_PKTUART_VERSION_PATCH
    );
    comp_id = hal_init(LITEXCNC_PKTUART_NAME);
    if (comp_id < 0) return comp_id;
    int result = register_pktuart_module();
    if (result < 0) return result;
    hal_ready(comp_id);
    return 0;
}

void rtapi_app_exit(void) {
    hal_exit(comp_id);
    LITEXCNC_PRINT_NO_DEVICE("LitexCNC PktUART module unloaded\n");
}

size_t required_write_buffer(void *inst) {
    litexcnc_pktuart_t *m = (litexcnc_pktuart_t *)inst;
    /* НОВОЕ: +3 слова на канал (baud_tuning_word, baud_silence_ticks,
       baud_apply) — должно точно совпадать с порядком и количеством
       регистров, добавленных в add_mmio_write_registers() в
       firmware/pktuart.py: tx_data* -> tx_length -> baud_tuning_word ->
       baud_silence_ticks -> baud_apply -> parity_mode -> parity_apply.
       НОВОЕ (parity): ещё +2 слова (parity_mode, parity_apply). */
    size_t per_ch = 4 + ((m->max_packet_size + 3) & ~3) + 3 * 4 + 2 * 4;
    return m->num_channels * per_ch;
}

size_t required_read_buffer(void *inst) {
    litexcnc_pktuart_t *m = (litexcnc_pktuart_t *)inst;
    /* НОВОЕ: +2 слова на канал (baud_tuning_word_active,
       baud_silence_ticks_active) — должно точно совпадать с порядком
       регистров в add_mmio_read_registers(): status -> rx_length ->
       rx_data* -> baud_tuning_word_active -> baud_silence_ticks_active
       -> parity_mode_active.
       НОВОЕ (parity): ещё +1 слово (parity_mode_active). parity_error
       НЕ добавляет слова — это бит существующего status-регистра. */
    size_t per_ch = 4 + 4 + ((m->max_packet_size + 3) & ~3) + 2 * 4 + 1 * 4;
    size_t total = m->num_channels * per_ch;
    return total;
}

size_t litexcnc_pktuart_init(
    litexcnc_module_instance_t **module,
    litexcnc_t *litexcnc,
    uint8_t **config
) {
    int r, i, j;
    char base_name[HAL_NAME_LEN + 1];
    char name[HAL_NAME_LEN + 1];

    uint32_t num_channels = be32toh(*(uint32_t*)*config);
    (*config) += 4;
    uint32_t fw_max_packet_size = be32toh(*(uint32_t*)*config);
    (*config) += 4;

    LITEXCNC_PRINT_NO_DEVICE("=== PKTUART DRIVER BUILD MARKER: CANARY-V7 ===\n");
    LITEXCNC_PRINT_NO_DEVICE("PktUART: num_channels=%u max_packet_size=%u\n",
        num_channels, fw_max_packet_size);

    if (num_channels == 0 || num_channels > PKTUART_MAX_CHANNELS) {
        LITEXCNC_ERR_NO_DEVICE("PktUART: invalid num_channels=%u\n", num_channels);
        return -EINVAL;
    }

    (*module) = (litexcnc_module_instance_t *)hal_malloc(
        sizeof(litexcnc_module_instance_t));
    (*module)->prepare_write = &litexcnc_pktuart_prepare_write;
    (*module)->process_read  = &litexcnc_pktuart_process_read;
    (*module)->instance_data = hal_malloc(sizeof(litexcnc_pktuart_t));

    litexcnc_pktuart_t *pktuart = (litexcnc_pktuart_t *)(*module)->instance_data;
    pktuart->num_channels    = num_channels;
    pktuart->max_packet_size = fw_max_packet_size;

    for (i = 0; i < (int)num_channels; i++) {

        LITEXCNC_CREATE_BASENAME("pktuart", i);

        LITEXCNC_CREATE_HAL_PIN("send-length", u32, HAL_IN,
            &pktuart->channels[i].pin.send_length);

        for (j = 0; j < PKTUART_MAX_PACKET; j++) {
            rtapi_snprintf(name, sizeof(name), "%s.send-data-%02d", base_name, j);
            r = hal_pin_u32_new(name, HAL_IN,
                &pktuart->channels[i].pin.send_data[j],
                litexcnc->fpga->comp_id);
            if (r < 0) {
                LITEXCNC_ERR_NO_DEVICE("Error adding pin '%s'\n", name);
                return r;
            }
        }

        LITEXCNC_CREATE_HAL_PIN("recv-length", u32, HAL_OUT,
            &pktuart->channels[i].pin.recv_length);

        for (j = 0; j < PKTUART_MAX_PACKET; j++) {
            rtapi_snprintf(name, sizeof(name), "%s.recv-data-%02d", base_name, j);
            r = hal_pin_u32_new(name, HAL_OUT,
                &pktuart->channels[i].pin.recv_data[j],
                litexcnc->fpga->comp_id);
            if (r < 0) {
                LITEXCNC_ERR_NO_DEVICE("Error adding pin '%s'\n", name);
                return r;
            }
        }

        LITEXCNC_CREATE_HAL_PIN("busy", bit, HAL_OUT,
            &pktuart->channels[i].pin.busy);

        LITEXCNC_CREATE_HAL_PIN("error", bit, HAL_OUT,
            &pktuart->channels[i].pin.error);

        /* НОВОЕ: runtime baudrate — пины конфигурации */
        LITEXCNC_CREATE_HAL_PIN("baud-tuning-word", u32, HAL_IN,
            &pktuart->channels[i].pin.baud_tuning_word);

        LITEXCNC_CREATE_HAL_PIN("baud-silence-ticks", u32, HAL_IN,
            &pktuart->channels[i].pin.baud_silence_ticks);

        LITEXCNC_CREATE_HAL_PIN("baud-apply", bit, HAL_IN,
            &pktuart->channels[i].pin.baud_apply);

        LITEXCNC_CREATE_HAL_PIN("baud-tuning-word-active", u32, HAL_OUT,
            &pktuart->channels[i].pin.baud_tuning_word_active);

        LITEXCNC_CREATE_HAL_PIN("baud-silence-ticks-active", u32, HAL_OUT,
            &pktuart->channels[i].pin.baud_silence_ticks_active);

        LITEXCNC_CREATE_HAL_PIN("baud-applied", bit, HAL_OUT,
            &pktuart->channels[i].pin.baud_applied);

        /* НОВОЕ: runtime parity — пины конфигурации */
        LITEXCNC_CREATE_HAL_PIN("parity-mode", u32, HAL_IN,
            &pktuart->channels[i].pin.parity_mode);

        LITEXCNC_CREATE_HAL_PIN("parity-apply", bit, HAL_IN,
            &pktuart->channels[i].pin.parity_apply);

        LITEXCNC_CREATE_HAL_PIN("parity-mode-active", u32, HAL_OUT,
            &pktuart->channels[i].pin.parity_mode_active);

        LITEXCNC_CREATE_HAL_PIN("parity-applied", bit, HAL_OUT,
            &pktuart->channels[i].pin.parity_applied);

        LITEXCNC_CREATE_HAL_PIN("parity-error", bit, HAL_OUT,
            &pktuart->channels[i].pin.parity_error);

        LITEXCNC_PRINT_NO_DEVICE("PktUART: channel %d OK\n", i);
    }

    return 0;
}

int litexcnc_pktuart_prepare_write(void *inst, uint8_t **data, int period) {
    litexcnc_pktuart_t *m = (litexcnc_pktuart_t *)inst;
    int i, j, w;
    size_t aligned = (m->max_packet_size + 3) & ~3;
    size_t num_words = aligned / 4;

    for (i = 0; i < m->num_channels; i++) {
        uint32_t send_len = *m->channels[i].pin.send_length;
        if (send_len > (uint32_t)m->max_packet_size)
            send_len = m->max_packet_size;

        int do_trace = (send_len > 0 && i == 0);
        if (do_trace) {
            LITEXCNC_PRINT_NO_DEVICE("PktUART WRITE ch%d: send_len=%u\n", i, send_len);
            LITEXCNC_PRINT_NO_DEVICE("  Raw send_data[] pins: [");
            for (j = 0; j < (int)send_len; j++) {
                rtapi_print("%02X ", *m->channels[i].pin.send_data[j] & 0xFF);
            }
            rtapi_print("]\n");
            debug_print_budget = 5;  /* всего 5 попыток трейса, чтобы не заспамить */
        }

        /* ВАЖНО: сначала пишем данные (tx_data), потом длину (send_length) —
           это "триггер", на который реагирует FSM в прошивке. Если триггер
           физически идёт раньше данных в общем write-буфере, FSM может
           среагировать до того, как свежие данные реально долетели по
           Ethernet (гонка) — отсюда искажённые/пустые байты при реальной
           передаче. Порядок здесь должен точно совпадать с порядком
           регистрации регистров в add_mmio_write_registers() в firmware. */
        for (w = 0; w < (int)num_words; w++) {
            uint32_t word = 0;
            for (j = 0; j < 4; j++) {
                int idx = w * 4 + j;
                if (idx < (int)send_len) {
                    uint32_t byte_val = *m->channels[i].pin.send_data[idx] & 0xFF;
                    word |= (byte_val << (8 * j));
                }
            }
            if (do_trace && debug_print_budget > 0) {
                LITEXCNC_PRINT_NO_DEVICE(
                    "  word[%d] (до htobe32) = 0x%08X\n", w, word);
            }
            uint32_t word_be = htobe32(word);
            *(uint32_t*)(*data + w * 4) = word_be;
            if (do_trace && debug_print_budget > 0) {
                LITEXCNC_PRINT_NO_DEVICE(
                    "  word[%d] после htobe32, байты в буфере = %02X %02X %02X %02X\n",
                    w, (*data)[w*4], (*data)[w*4+1], (*data)[w*4+2], (*data)[w*4+3]);
            }
        }
        *data += aligned;

        if (do_trace && debug_print_budget > 0) {
            debug_print_budget--;
        }

        /* Триггер — пишется ПОСЛЕДНИМ */
        *(uint32_t*)(*data) = htobe32(send_len);
        *data += 4;

        if (*m->channels[i].pin.busy || send_len == 0) {
            *m->channels[i].pin.send_length = 0;
        }

        /* НОВОЕ: runtime baudrate — пишем в порядке, точно совпадающем
           с add_mmio_write_registers() в firmware/pktuart.py:
           baud_tuning_word -> baud_silence_ticks -> baud_apply.
           baud_apply — тоже своего рода триггер, поэтому логически идёт
           последним, как и send_length выше. */
        *(uint32_t*)(*data) = htobe32(*m->channels[i].pin.baud_tuning_word);
        *data += 4;

        *(uint32_t*)(*data) = htobe32(*m->channels[i].pin.baud_silence_ticks);
        *data += 4;

        *(uint32_t*)(*data) = htobe32(*m->channels[i].pin.baud_apply ? 1u : 0u);
        *data += 4;

        /* НОВОЕ (parity): пишем в порядке, точно совпадающем с
           add_mmio_write_registers(): ... -> baud_apply ->
           parity_mode -> parity_apply. */
        *(uint32_t*)(*data) = htobe32(*m->channels[i].pin.parity_mode);
        *data += 4;

        *(uint32_t*)(*data) = htobe32(*m->channels[i].pin.parity_apply ? 1u : 0u);
        *data += 4;
    }
    return 0;
}

int litexcnc_pktuart_process_read(void *inst, uint8_t **data, int period) {
    litexcnc_pktuart_t *m = (litexcnc_pktuart_t *)inst;
    int i, j, w;
    size_t aligned = (m->max_packet_size + 3) & ~3;
    size_t num_words = aligned / 4;

    for (i = 0; i < m->num_channels; i++) {
        uint32_t status = be32toh(*(uint32_t*)(*data));
        *data += 4;

        *m->channels[i].pin.busy  = (status & 0x01) ? 1 : 0;
        *m->channels[i].pin.error = (status & 0x02) ? 1 : 0;
        /* НОВОЕ (parity): бит 2 существующего status-регистра — не
           потребовался новый CSR, см. Cat(busy, error, parity_error)
           в firmware/pktuart.py. */
        *m->channels[i].pin.parity_error = (status & 0x04) ? 1 : 0;

        uint32_t recv_len = be32toh(*(uint32_t*)(*data));
        *data += 4;

        if (recv_len > (uint32_t)m->max_packet_size)
            recv_len = m->max_packet_size;

        *m->channels[i].pin.recv_length = recv_len;

        for (w = 0; w < (int)num_words; w++) {
            uint32_t word = be32toh(*(uint32_t*)(*data + w * 4));
            for (j = 0; j < 4; j++) {
                int idx = w * 4 + j;
                if (idx < m->max_packet_size) {
                    if ((uint32_t)idx < recv_len)
                        *m->channels[i].pin.recv_data[idx] = (word >> (8 * j)) & 0xFF;
                    else
                        *m->channels[i].pin.recv_data[idx] = 0;
                }
            }
        }
        *data += aligned;

        /* НОВОЕ: runtime baudrate — читаем в порядке, точно совпадающем
           с add_mmio_read_registers() в firmware/pktuart.py:
           baud_tuning_word_active -> baud_silence_ticks_active. */
        uint32_t tuning_word_active = be32toh(*(uint32_t*)(*data));
        *data += 4;
        *m->channels[i].pin.baud_tuning_word_active = tuning_word_active;

        uint32_t silence_ticks_active = be32toh(*(uint32_t*)(*data));
        *data += 4;
        *m->channels[i].pin.baud_silence_ticks_active = silence_ticks_active;

        /* baud-applied — чисто программное сравнение "желаемого" (pending,
           IN-пин, тот же самый, что был отправлен в прошивку в prepare_write
           этого же цикла) и "активного" (то, что прошивка только что
           подтвердила эхом). Как только совпало — конфиг применён, и
           внешняя логика (userspace-скрипт или .hal) может опустить
           baud-apply. Мы НЕ опускаем baud-apply сами здесь: пока пин
           поднят, желаемое значение просто продолжает ретранслироваться
           в prepare_write каждый цикл — это безопасно и идемпотентно
           (FSM в IDLE защёлкивает те же значения повторно, ничего не
           портя), но лишняя работа. Явный сброс пина снаружи — сознательно
           оставлен на усмотрение вызывающей стороны. */
        *m->channels[i].pin.baud_applied =
            (tuning_word_active == *m->channels[i].pin.baud_tuning_word) &&
            (silence_ticks_active == *m->channels[i].pin.baud_silence_ticks);

        /* НОВОЕ (parity): читаем эхо parity_mode_active — порядок
           совпадает с add_mmio_read_registers(): ... ->
           baud_silence_ticks_active -> parity_mode_active. */
        uint32_t parity_mode_active = be32toh(*(uint32_t*)(*data));
        *data += 4;
        *m->channels[i].pin.parity_mode_active = parity_mode_active;

        /* parity-applied — та же схема сравнения pending/active, что и
           baud-applied выше. */
        *m->channels[i].pin.parity_applied =
            (parity_mode_active == *m->channels[i].pin.parity_mode);
    }
    return 0;
}

MODULE_LICENSE("GPL");
MODULE_AUTHOR("LitexCNC PktUART");
MODULE_DESCRIPTION("PktUART RS485/Modbus module for LitexCNC");
