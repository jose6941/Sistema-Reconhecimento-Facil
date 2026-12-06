#include "esp_camera.h"
#include <Arduino.h>
#include <WiFi.h>

// ===========================
// Select camera model in board_config.h
// ===========================
#include "board_config.h"

// ===========================================================================
// BROWNOUT (detector de queda de tensão)
// Mantido ATIVO. Desativá-lo não resolve queda de tensão: apenas troca o
// reset por travamentos e imagem corrompida. Corrija a alimentação (ver
// alteracoes_hardware.txt). Use 1 somente para diagnóstico em bancada.
// ===========================================================================
#define DESATIVAR_BROWNOUT 0
#if DESATIVAR_BROWNOUT
#include "soc/rtc_cntl_reg.h"
#include "soc/soc.h"
#endif

// ===========================================================================
// CLOCK DA CÂMERA (XCLK)
// 20 MHz é o padrão do OV2640 (maior FPS). Se ainda houver linhas após
// corrigir a alimentação, teste 10 MHz e registre o resultado no TCC.
// ===========================================================================
#define CAM_XCLK_HZ 20000000

// ===========================
// WiFi credentials
// ===========================
// As credenciais vêm do arquivo secrets.h, gerado a partir do .env:
//   cd CameraWebServer && python3 gerar_secrets.py
// Sem o secrets.h, usa os placeholders abaixo (edite-os manualmente se
// preferir).
#if __has_include("secrets.h")
#include "secrets.h"
#else
#define WIFI_SSID "**********"
#define WIFI_PASSWORD "**********"
#endif

const char *ssid = WIFI_SSID;
const char *password = WIFI_PASSWORD;

void startCameraServer();
void setupLedFlash();

static void reiniciarComMensagem(const char *msg) {
  Serial.println(msg);
  delay(2000);
  ESP.restart();
}

static void conectarWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false); // Sem economia de energia: menor latência
  WiFi.setAutoReconnect(true);
  WiFi.begin(ssid, password);

  // Potência de transmissão: padrão (máxima). Reduzir derruba o sinal e o FPS.
  // Só teste a linha abaixo se, COM a fonte corrigida, ainda houver riscos:
  // WiFi.setTxPower(WIFI_POWER_15dBm);

  Serial.print("Conectando ao WiFi");
  unsigned long inicio = millis();
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
    if (millis() - inicio > 30000) {
      reiniciarComMensagem(
          "\n[ERRO] Wi-Fi nao conectou em 30 s. Reiniciando...");
    }
  }
  Serial.printf("\nWiFi conectado! RSSI: %d dBm\n", WiFi.RSSI());
  if (WiFi.RSSI() < -70) {
    Serial.println(
        "[AVISO] Sinal fraco (< -70 dBm): espere FPS baixo e travamentos.");
  }
}

void setup() {
#if DESATIVAR_BROWNOUT
  WRITE_PERI_REG(RTC_CNTL_BROWN_OUT_REG, 0);
#endif

  Serial.begin(115200);
  Serial.setDebugOutput(false);
  Serial.println();

  camera_config_t config;
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer = LEDC_TIMER_0;
  config.pin_d0 = Y2_GPIO_NUM;
  config.pin_d1 = Y3_GPIO_NUM;
  config.pin_d2 = Y4_GPIO_NUM;
  config.pin_d3 = Y5_GPIO_NUM;
  config.pin_d4 = Y6_GPIO_NUM;
  config.pin_d5 = Y7_GPIO_NUM;
  config.pin_d6 = Y8_GPIO_NUM;
  config.pin_d7 = Y9_GPIO_NUM;
  config.pin_xclk = XCLK_GPIO_NUM;
  config.pin_pclk = PCLK_GPIO_NUM;
  config.pin_vsync = VSYNC_GPIO_NUM;
  config.pin_href = HREF_GPIO_NUM;
  config.pin_sccb_sda = SIOD_GPIO_NUM;
  config.pin_sccb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn = PWDN_GPIO_NUM;
  config.pin_reset = RESET_GPIO_NUM;

  config.xclk_freq_hz = CAM_XCLK_HZ;
  config.frame_size =
      FRAMESIZE_CIF; // 400x296: bom equilíbrio entre FPS e detalhe do rosto
  config.pixel_format = PIXFORMAT_JPEG;
  config.grab_mode = CAMERA_GRAB_LATEST; // Sempre o quadro mais recente
  config.fb_location = CAMERA_FB_IN_PSRAM;
  config.jpeg_quality = 12; // 10 a 12: boa nitidez sem frames grandes demais
  config.fb_count = 2;

  if (config.pixel_format == PIXFORMAT_JPEG) {
    if (!psramFound()) {
      config.frame_size = FRAMESIZE_QVGA;
      config.fb_location = CAMERA_FB_IN_DRAM;
      config.fb_count = 1;
      config.jpeg_quality = 14;
      Serial.println(
          "[AVISO] PSRAM nao encontrada. Habilite PSRAM no menu da IDE.");
    }
  } else {
    config.frame_size = FRAMESIZE_240X240;
#if CONFIG_IDF_TARGET_ESP32S3
    config.fb_count = 2;
#endif
  }

#if defined(CAMERA_MODEL_ESP_EYE)
  pinMode(13, INPUT_PULLUP);
  pinMode(14, INPUT_PULLUP);
#endif

  esp_err_t err = esp_camera_init(&config);
  if (err != ESP_OK) {
    Serial.printf("Camera init failed with error 0x%x\n", err);
    // Normalmente: cabo flat mal encaixado ou alimentação insuficiente.
    reiniciarComMensagem("[ERRO] Falha ao iniciar a camera. Reiniciando...");
  }

  sensor_t *s = esp_camera_sensor_get();

  // =========================================================================
  // CALIBRAÇÃO DO OV2640 PARA RECONHECIMENTO FACIAL (TCC IFSP)
  // =========================================================================
  if (s->id.PID == OV2640_PID) {
    s->set_framesize(s, FRAMESIZE_CIF);

    s->set_vflip(s, 0);          // 1 se a imagem estiver de ponta-cabeça
    s->set_hmirror(s, 0);        // 1 para imagem espelhada
    s->set_brightness(s, 1);     // Leve clareamento
    s->set_contrast(s, 0);       // Neutro
    s->set_saturation(s, 0);     // Cores naturais
    s->set_special_effect(s, 0); // Sem efeitos
    s->set_colorbar(s, 0);

    // Balanço de branco automático
    s->set_whitebal(s, 1);
    s->set_awb_gain(s, 1);
    s->set_wb_mode(s, 0);

    // Exposição e ganho
    s->set_exposure_ctrl(s, 1); // Exposição automática
    s->set_aec2(s, 0);          // AEC2 desligado (evita oscilação de brilho)
    s->set_ae_level(s, 1);      // +1: compensa a região do rosto
    s->set_gain_ctrl(s, 1);     // Ganho automático
    // Teto de ganho 8X (antes 16X). Ganho alto = granulado ("chiado") que
    // prejudica o LBPH. Se o ambiente for bem iluminado, teste 4X.
    s->set_gainceiling(s, GAINCEILING_8X);

    // Correções de imagem
    s->set_bpc(s, 1);     // Black Pixel Correction
    s->set_wpc(s, 1);     // White Pixel Correction (pixels "quentes")
    s->set_raw_gma(s, 1); // Gama LIGADO: sem ele os meios-tons ficam escuros
    s->set_lenc(
        s, 1); // Lens Correction LIGADO: corrige a vinheta (bordas escuras)
    s->set_dcw(s, 1); // Downsize em hardware (necessário para CIF)
  } else if (s->id.PID == OV3660_PID) {
    s->set_vflip(s, 1);
    s->set_brightness(s, 1);
    s->set_saturation(s, -2);
    s->set_framesize(s, FRAMESIZE_CIF);
  } else {
    s->set_framesize(s, FRAMESIZE_CIF);
  }

#if defined(CAMERA_MODEL_M5STACK_WIDE) || defined(CAMERA_MODEL_M5STACK_ESP32CAM)
  s->set_vflip(s, 1);
  s->set_hmirror(s, 1);
#endif

#if defined(CAMERA_MODEL_ESP32S3_EYE)
  s->set_vflip(s, 1);
#endif

#if defined(LED_GPIO_NUM)
  setupLedFlash(); // Mantenha o flash desligado: gera reflexo e picos de
                   // corrente
#endif

  conectarWiFi();
  startCameraServer();

  String ip = WiFi.localIP().toString();
  Serial.println("=================================================");
  Serial.println("Camera ESP32-CAM pronta para o reconhecimento!");
  Serial.printf("Interface Web:  http://%s/\n", ip.c_str());
  Serial.printf("Stream (MJPEG): http://%s:81/stream\n", ip.c_str());
  Serial.printf("Captura:        http://%s/capture\n", ip.c_str());
  Serial.println(
      "Obs.: o stream atende UM cliente por vez. Assista pelo painel");
  Serial.println(
      "      (/api/camera/stream do servidor), nao direto no ESP32.");
  Serial.println("=================================================");
}

void loop() {
  static unsigned long ultimoCheck = 0;
  static unsigned long desconectadoDesde = 0;
  static unsigned long ultimoRelatorio = 0;
  unsigned long agora = millis();

  // Vigia do Wi-Fi: tenta reconectar e reinicia se ficar 20 s fora
  if (agora - ultimoCheck >= 2000) {
    ultimoCheck = agora;
    if (WiFi.status() != WL_CONNECTED) {
      if (desconectadoDesde == 0) {
        desconectadoDesde = agora;
        Serial.println("[AVISO] Wi-Fi caiu. Tentando reconectar...");
        WiFi.reconnect();
      } else if (agora - desconectadoDesde > 20000) {
        reiniciarComMensagem("[ERRO] Sem Wi-Fi por 20 s. Reiniciando...");
      }
    } else {
      desconectadoDesde = 0;
    }
  }

  // Relatório periódico (útil para documentar a estabilidade no TCC)
  if (agora - ultimoRelatorio >= 30000) {
    ultimoRelatorio = agora;
    Serial.printf("[STATUS] RSSI %d dBm | heap livre %u | PSRAM livre %u\n",
                  WiFi.RSSI(), ESP.getFreeHeap(), ESP.getFreePsram());
  }

  delay(100);
}
