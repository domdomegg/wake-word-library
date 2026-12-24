#include "voice_assistant.h"
#include "esphome/core/defines.h"

#ifdef USE_VOICE_ASSISTANT

#include "esphome/components/socket/socket.h"
#include "esphome/core/application.h"
#include "esphome/core/log.h"
#include "esphome/core/progmem.h"
#include "esphome/core/preferences.h"

#include <cinttypes>
#include <cstdio>
#include <cstring>

#if defined(USE_MICRO_WAKE_WORD) && defined(USE_VOICE_ASSISTANT_RUNTIME_MODEL)
#include "esphome/components/micro_wake_word/model_data.h"
#include "esphome/components/json/json_util.h"
#include "esphome/components/sha256/sha256.h"

#include <algorithm>
#include <memory>
#endif

namespace esphome::voice_assistant {

ESPHOME_LOG_TAG(TAG, "voice_assistant");

static constexpr uint32_t RESET_CONVERSATION_TIMEOUT_ID = 0;
static constexpr uint32_t PLAYBACK_TIMEOUT_ID = 1;
static constexpr uint32_t SPEAKER_IDLE_TIMEOUT_ID = 2;
static constexpr uint32_t TIMER_TICK_INTERVAL_ID = 3;
static constexpr uint32_t WAKE_WORD_VERDICT_TIMEOUT_ID = 4;
static constexpr uint32_t RUN_END_TIMEOUT_ID = 5;

// Fallback for a run whose RUN_END never arrives
static constexpr uint32_t RUN_END_TIMEOUT_MS = 2000;

#ifdef SAMPLE_RATE_HZ
#undef SAMPLE_RATE_HZ
#endif

static const size_t SAMPLE_RATE_HZ = 16000;

static const size_t RING_BUFFER_SAMPLES = 512 * SAMPLE_RATE_HZ / 1000;  // 512 ms * 16 kHz/ 1000 ms
static const size_t RING_BUFFER_SIZE = RING_BUFFER_SAMPLES * sizeof(int16_t);
static const size_t SEND_BUFFER_SAMPLES = 32 * SAMPLE_RATE_HZ / 1000;  // 32ms * 16kHz / 1000ms
static const size_t SEND_BUFFER_SIZE = SEND_BUFFER_SAMPLES * sizeof(int16_t);
static const size_t RECEIVE_SIZE = 1024;
// Stall watchdog, re-armed from loop() while playback runs. Waiting for playback
// to start uses tts_playback_start_timeout_ instead (home-assistant-voice-pe#621).
static constexpr uint32_t PLAYBACK_STALL_TIMEOUT_MS = 2000;

static const size_t SPEAKER_BUFFER_SIZE = 16 * RECEIVE_SIZE;

// If one microphone channel keeps producing audio while another configured channel produces none for this
// long, treat the silent channel as failed and stop the stream. A working microphone exposes a chunk every
// SEND_BUFFER_SAMPLES (32 ms), so this is far longer than any legitimate gap between chunks.
static const uint32_t AUDIO_CHANNEL_STALL_TIMEOUT_MS = 2000;

#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
// Room for live audio while the buffered audio is sent
static constexpr uint32_t WAKE_WORD_AUDIO_HEADROOM_MS = 1000;
static constexpr uint32_t WAKE_WORD_DETECTION_MAX_AGE_MS = 1000;

static size_t trim_audio_source(audio::RingBufferAudioSource *source,
                                const std::weak_ptr<ring_buffer::RingBuffer> &weak_ring_buffer, size_t target_bytes) {
  std::shared_ptr<ring_buffer::RingBuffer> ring_buffer = weak_ring_buffer.lock();
  if ((source == nullptr) || (ring_buffer == nullptr)) {
    return 0;
  }
  while (true) {
    source->fill(0);
    const size_t exposed = source->available();
    const size_t buffered = exposed + ring_buffer->available();
    // Whole samples only
    const size_t excess = (buffered > target_bytes) ? ((buffered - target_bytes) & ~(sizeof(int16_t) - 1)) : 0;
    if ((excess == 0) || (exposed == 0)) {
      return buffered;
    }
    source->consume(std::min(exposed, excess));
  }
}
#endif

VoiceAssistant::VoiceAssistant() { global_voice_assistant = this; }

void VoiceAssistant::setup() {
#if defined(USE_MICRO_WAKE_WORD) && defined(USE_VOICE_ASSISTANT_RUNTIME_MODEL)
  // Read the stored wake word slots before any configuration request can consult them.
  this->load_runtime_slots_();
#endif

  this->mic_source_->add_data_callback([this](const microphone::AudioCapture &capture) {
    std::shared_ptr<ring_buffer::RingBuffer> temp_ring_buffer = this->ring_buffer_.lock();
    if (temp_ring_buffer != nullptr) {
      temp_ring_buffer->write((void *) capture.data.data(), capture.data.size());
    }
  });

  // Second microphone channel
  if (this->mic_source2_ != nullptr) {
    this->mic_source2_->add_data_callback([this](const microphone::AudioCapture &capture) {
      std::shared_ptr<ring_buffer::RingBuffer> temp_ring_buffer = this->ring_buffer2_.lock();
      if (temp_ring_buffer != nullptr) {
        temp_ring_buffer->write((void *) capture.data.data(), capture.data.size());
      }
    });
  }

#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
  this->micro_wake_word_->add_on_wake_word_detected_callback([this](const micro_wake_word::DetectionEvent &event) {
    constexpr float uint8_to_float_divisor = 255.0f;
    this->detection_.id = (event.id != nullptr) ? *event.id : "";
    this->detection_.probability = event.average_probability / uint8_to_float_divisor;
    this->detection_.probability_cutoff = event.probability_cutoff / uint8_to_float_divisor;
    this->detection_.detected_at = millis();
  });
#endif

#ifdef USE_MEDIA_PLAYER
  if (this->media_player_ != nullptr) {
    this->media_player_->add_on_state_callback([this](media_player::MediaPlayerState state) {
      switch (state) {
        case media_player::MediaPlayerState::MEDIA_PLAYER_STATE_ANNOUNCING:
          if (this->media_player_response_state_ == MediaPlayerResponseState::URL_SENT) {
            // State changed to announcing after receiving the url
            this->media_player_response_state_ = MediaPlayerResponseState::PLAYING;
          }
          break;
        default:
          if (this->media_player_response_state_ == MediaPlayerResponseState::PLAYING) {
            // No longer announcing the TTS response
            this->media_player_response_state_ = MediaPlayerResponseState::FINISHED;
          }
          break;
      }
    });
  }
#endif
}

float VoiceAssistant::get_setup_priority() const { return setup_priority::AFTER_CONNECTION; }

bool VoiceAssistant::start_udp_socket_() {
#if USE_NETWORK_IPV4
  this->socket_ = socket::socket(AF_INET, SOCK_DGRAM, IPPROTO_IP);
#else
  this->socket_ = socket::socket_ip(SOCK_DGRAM, IPPROTO_IP);
#endif
  if (this->socket_ == nullptr) {
    ESP_LOGE(TAG, "Could not create socket");
    this->mark_failed();
    return false;
  }
  int enable = 1;
  int err = this->socket_->setsockopt(SOL_SOCKET, SO_REUSEADDR, &enable, sizeof(int));
  if (err != 0) {
    ESP_LOGW(TAG, "Socket unable to set reuseaddr: errno %d", err);
    // we can still continue
  }
  err = this->socket_->setblocking(false);
  if (err != 0) {
    ESP_LOGE(TAG, "Socket unable to set nonblocking mode: errno %d", err);
    this->mark_failed();
    return false;
  }

#ifdef USE_SPEAKER
  if (this->speaker_ != nullptr) {
    struct sockaddr_storage server;

    socklen_t sl = socket::set_sockaddr_any((struct sockaddr *) &server, sizeof(server), 6055);
    if (sl == 0) {
      ESP_LOGE(TAG, "Socket unable to set sockaddr: errno %d", errno);
      this->mark_failed();
      return false;
    }

    err = this->socket_->bind((struct sockaddr *) &server, sizeof(server));
    if (err != 0) {
      ESP_LOGE(TAG, "Socket unable to bind: errno %d", errno);
      this->mark_failed();
      return false;
    }
  }
#endif
  this->udp_socket_running_ = true;
  return true;
}

bool VoiceAssistant::allocate_buffers_() {
#ifdef USE_SPEAKER
  if ((this->speaker_ != nullptr) && (this->speaker_buffer_ == nullptr)) {
    RAMAllocator<uint8_t> speaker_allocator;
    this->speaker_buffer_ = speaker_allocator.allocate(SPEAKER_BUFFER_SIZE);
    if (this->speaker_buffer_ == nullptr) {
      ESP_LOGW(TAG, "Could not allocate speaker buffer");
      return false;
    }
  }
#endif

  if (this->audio_source_ == nullptr) {
    std::shared_ptr<ring_buffer::RingBuffer> temp_ring_buffer =
        ring_buffer::RingBuffer::create(this->ring_buffer_size_());
    if (temp_ring_buffer == nullptr) {
      ESP_LOGE(TAG, "Could not allocate ring buffer");
      return false;
    }
    // Zero-copy source that reads directly from the ring buffer; frame-aligned to never split an int16 sample.
    this->audio_source_ = audio::RingBufferAudioSource::create(temp_ring_buffer, SEND_BUFFER_SIZE, sizeof(int16_t));
    if (this->audio_source_ == nullptr) {
      ESP_LOGE(TAG, "Could not allocate audio source");
      return false;
    }
    this->ring_buffer_ = temp_ring_buffer;
  }

  // Second microphone channel
  if ((this->mic_source2_ != nullptr) && (this->audio_source2_ == nullptr)) {
    std::shared_ptr<ring_buffer::RingBuffer> temp_ring_buffer =
        ring_buffer::RingBuffer::create(this->ring_buffer_size_());
    if (temp_ring_buffer == nullptr) {
      ESP_LOGE(TAG, "Could not allocate second ring buffer");
      return false;
    }
    this->audio_source2_ = audio::RingBufferAudioSource::create(temp_ring_buffer, SEND_BUFFER_SIZE, sizeof(int16_t));
    if (this->audio_source2_ == nullptr) {
      ESP_LOGE(TAG, "Could not allocate second audio source");
      return false;
    }
    this->ring_buffer2_ = temp_ring_buffer;
  }

  return true;
}

size_t VoiceAssistant::ring_buffer_size_() const {
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
  if (this->is_wake_word_audio_active()) {
    return (this->wake_word_audio_buffer_duration_ + WAKE_WORD_AUDIO_HEADROOM_MS) * SAMPLE_RATE_HZ / 1000 *
           sizeof(int16_t);
  }
#endif
  return RING_BUFFER_SIZE;
}

void VoiceAssistant::clear_buffers_(bool clear_microphone_audio) {
  if (clear_microphone_audio && (this->audio_source_ != nullptr)) {
    this->audio_source_->clear_buffered_data();
  }

  // Second microphone channel
  if (clear_microphone_audio && (this->audio_source2_ != nullptr)) {
    this->audio_source2_->clear_buffered_data();
  }

  // Reset the multi-channel stall watchdog (see audio_channel_stall_start_).
  this->audio_channel_stall_start_ = 0;

#ifdef USE_SPEAKER
  if ((this->speaker_ != nullptr) && (this->speaker_buffer_ != nullptr)) {
    memset(this->speaker_buffer_, 0, SPEAKER_BUFFER_SIZE);

    this->speaker_buffer_size_ = 0;
    this->speaker_buffer_index_ = 0;
    this->speaker_bytes_received_ = 0;
  }
#endif
}

void VoiceAssistant::deallocate_buffers_() {
  // Destroying each source releases its ring buffer; the matching weak_ptr then expires automatically.
  this->audio_source_.reset();

  // Second microphone channel
  this->audio_source2_.reset();

#ifdef USE_SPEAKER
  if ((this->speaker_ != nullptr) && (this->speaker_buffer_ != nullptr)) {
    RAMAllocator<uint8_t> speaker_deallocator;
    speaker_deallocator.deallocate(this->speaker_buffer_, SPEAKER_BUFFER_SIZE);
    this->speaker_buffer_ = nullptr;
  }
#endif
}

void VoiceAssistant::reset_conversation_id() {
  this->conversation_id_ = "";
  ESP_LOGD(TAG, "reset conversation ID");
}

void VoiceAssistant::stream_api_audio_() {
  // Both microphone channels are sent together, if configured. Home Assistant feeds one of the
  // channels to its speech-to-text stream and treats an empty payload on that channel as
  // end-of-stream, and the device cannot know which channel it picked, so only send once every
  // configured channel has audio exposed, and always send them together. We don't target any
  // particular message size: Home Assistant re-chunks the audio, and each fill() exposes at most
  // SEND_BUFFER_SIZE bytes.
  while (true) {
    // fill() exposes a new chunk, or returns 0 if a previous chunk is still exposed; available()
    // reports the currently exposed bytes either way.
    this->audio_source_->fill(0);
    size_t available = this->audio_source_->available();
    size_t available2 = 0;
    if (this->audio_source2_ != nullptr) {
      this->audio_source2_->fill(0);
      available2 = this->audio_source2_->available();
    }

    const bool channel_empty = (available == 0);
    const bool channel2_empty = (this->audio_source2_ != nullptr) && (available2 == 0);
    if (channel_empty || channel2_empty) {
      // A configured channel has no audio yet, so keep any chunk exposed on the other channel for the
      // next pass rather than sending an empty payload.
      this->handle_channel_stall_(available, available2);
      break;
    }

    // Both channels have audio exposed; clear any in-progress stall timer.
    this->audio_channel_stall_start_ = 0;

    api::VoiceAssistantAudio msg;
    // Zero-copy: send_message() copies the data out before we consume it.
    msg.data = this->audio_source_->data();
    msg.data_len = available;
    if (this->audio_source2_ != nullptr) {
      msg.data2 = this->audio_source2_->data();
      msg.data2_len = available2;
    }

    if (!this->api_client_->send_message(msg)) {
      // Keep the chunk exposed and retry next pass, the same shape as
      // APIConnection::try_send_camera_image_(): the slice is only lost if
      // the ring buffer overflows before the TCP buffer clears, instead of
      // on every refusal. The api layer already reports the refusal at V.
      return;
    }

    this->audio_source_->consume(available);
    if (this->audio_source2_ != nullptr) {
      this->audio_source2_->consume(available2);
    }
  }
}

void VoiceAssistant::handle_channel_stall_(size_t available, size_t available2) {
  // Called when at least one configured channel has no audio exposed. When one channel has data and the
  // other does not, watch how long the empty channel stays starved: Home Assistant has no stream timeout
  // and would never tell us to stop, so a channel that fails outright would otherwise hang streaming
  // forever with the live channel's chunk held. Stop the stream with an error after a prolonged imbalance.
  if ((available == 0) && (available2 == 0)) {
    // Both channels are idle (no audio buffered yet); normal, not a stalled channel.
    this->audio_channel_stall_start_ = 0;
    return;
  }

  const uint32_t now = App.get_loop_component_start_time();
  if (this->audio_channel_stall_start_ == 0) {
    this->audio_channel_stall_start_ = now;
  } else if ((now - this->audio_channel_stall_start_) >= AUDIO_CHANNEL_STALL_TIMEOUT_MS) {
    ESP_LOGW(TAG, "Mic channel %d stalled, stopping stream", (available == 0) ? 0 : 1);
    this->audio_channel_stall_start_ = 0;
    this->signal_stop_();
    this->set_state_(State::STOP_MICROPHONE, State::IDLE);
    this->defer([this]() {
      this->error_trigger_.trigger("mic-channel-stalled", "A microphone channel stopped producing audio");
    });
  }
}

void VoiceAssistant::loop() {
#if defined(USE_MICRO_WAKE_WORD) && defined(USE_VOICE_ASSISTANT_RUNTIME_MODEL)
  if (this->micro_wake_word_ != nullptr) {
    for (const auto &id : this->micro_wake_word_->remove_failed_runtime_models()) {
      this->abandon_runtime_model_(id);
    }
  }
#endif

  if (this->api_client_ == nullptr && this->state_ != State::IDLE && this->state_ != State::STOP_MICROPHONE &&
      this->state_ != State::STOPPING_MICROPHONE) {
    if (this->mic_source_->is_running() || (this->mic_source2_ && this->mic_source2_->is_running()) ||
        this->state_ == State::STARTING_MICROPHONE) {
      this->set_state_(State::STOP_MICROPHONE, State::IDLE);
    } else {
      this->set_state_(State::IDLE, State::IDLE);
    }
    this->continuous_ = false;
    this->signal_stop_();
    this->clear_buffers_();
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
    this->clear_wake_word_verdict_();
#endif
    return;
  }
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
  this->update_wake_word_audio_();
#endif
  switch (this->state_) {
    case State::IDLE: {
      if (this->continuous_ && this->desired_state_ == State::IDLE) {
        this->idle_trigger_.trigger();
        this->set_state_(State::START_MICROPHONE, State::START_PIPELINE);
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
      } else if (this->wake_word_audio_buffering_) {
        // Only microWakeWord detections use the buffered audio, so the microphone idles while it is stopped
        // (a software mute, say); the buffers stay allocated for when it runs again.
        if (this->micro_wake_word_->is_running()) {
          // Until the microphone runs again, drop what it buffered before it stopped, so a clip never joins audio
          // from before a mute to audio after it
          if (!this->mic_source_->is_running() && (this->audio_source_ != nullptr)) {
            this->audio_source_->clear_buffered_data();
            if (this->audio_source2_ != nullptr) {
              this->audio_source2_->clear_buffered_data();
            }
          }
          this->mic_source_->start();
          if (this->mic_source2_) {
            this->mic_source2_->start();
          }
        } else {
          this->mic_source_->stop();
          if (this->mic_source2_) {
            this->mic_source2_->stop();
          }
        }
#endif
      } else {
        this->deallocate_buffers_();
      }
      break;
    }
    case State::START_MICROPHONE: {
      ESP_LOGD(TAG, "Starting Microphone");
      if (!this->allocate_buffers_()) {
        this->status_set_error(LOG_STR("Failed to allocate buffers"));
        return;
      }
      if (this->status_has_error()) {
        this->status_clear_error();
      }
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
      this->clear_buffers_(!this->wake_word_audio_buffering_);
#else
      this->clear_buffers_();
#endif

      this->mic_source_->start();
      if (this->mic_source2_) {
        this->mic_source2_->start();
      }
      this->set_state_(State::STARTING_MICROPHONE);
      break;
    }
    case State::STARTING_MICROPHONE: {
      if (this->mic_source_->is_running() && (!this->mic_source2_ || this->mic_source2_->is_running())) {
        this->set_state_(this->desired_state_);
      }
      break;
    }
    case State::START_PIPELINE: {
      ESP_LOGD(TAG, "Requesting start");
      uint32_t flags = 0;
      if (!this->continue_conversation_ && this->use_wake_word_)
        flags |= api::enums::VOICE_ASSISTANT_REQUEST_USE_WAKE_WORD;
      if (this->silence_detection_)
        flags |= api::enums::VOICE_ASSISTANT_REQUEST_USE_VAD;
      api::VoiceAssistantAudioSettings audio_settings;
      audio_settings.noise_suppression_level = this->noise_suppression_level_;
      audio_settings.auto_gain = this->auto_gain_;
      audio_settings.volume_multiplier = this->volume_multiplier_;

      api::VoiceAssistantRequest msg;
      msg.start = true;
      msg.conversation_id = StringRef(this->conversation_id_);
      msg.flags = flags;
      msg.audio_settings = std::move(audio_settings);
      msg.wake_word_phrase = StringRef(this->wake_word_);
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
      if (this->wake_word_audio_buffering_) {
        const size_t bytes_per_ms = SAMPLE_RATE_HZ / 1000 * sizeof(int16_t);
        // Audio from after the detection belongs to the command, not the wake word
        const size_t command_bytes =
            this->start_with_detection_ ? (millis() - this->detection_.detected_at) * bytes_per_ms : 0;
        const size_t target_bytes =
            this->start_with_detection_ ? (this->wake_word_audio_buffer_duration_ * bytes_per_ms) + command_bytes : 0;
        const size_t buffered = trim_audio_source(this->audio_source_.get(), this->ring_buffer_, target_bytes);
        const size_t buffered2 = trim_audio_source(this->audio_source2_.get(), this->ring_buffer2_, target_bytes);
        if (this->start_with_detection_) {
          const size_t wake_word_bytes = buffered - std::min(buffered, command_bytes);
          const size_t wake_word_bytes2 = buffered2 - std::min(buffered2, command_bytes);
          msg.wake_word_id = StringRef(this->detection_.id);
          msg.wake_word_audio_bytes = wake_word_bytes;
          msg.wake_word_audio_bytes2 = wake_word_bytes2;
          msg.wake_word_probability = this->detection_.probability;
          msg.wake_word_probability_cutoff = this->detection_.probability_cutoff;
          ESP_LOGD(TAG, "Sending %zu/%zu bytes of wake word audio for %s", wake_word_bytes, wake_word_bytes2,
                   this->detection_.id.c_str());
        }
      }
      this->detection_.detected_at = 0;
#endif

      // Reset media player state tracking
#ifdef USE_MEDIA_PLAYER
      if (this->media_player_ != nullptr) {
        this->media_player_response_state_ = MediaPlayerResponseState::IDLE;
      }
#endif

      // No client: on_client_connected re-arms instead. A start during the RUN_END wait shares one on_end.
      this->end_pending_ = this->api_client_ != nullptr;
      this->end_run_();
      if (this->api_client_ == nullptr || !this->api_client_->send_message(msg)) {
        ESP_LOGW(TAG, "Could not request start");
        this->error_trigger_.trigger("not-connected", "Could not request start");
        this->continuous_ = false;
        this->set_state_(State::IDLE, State::IDLE);
        break;
      }
      this->set_timeout(RESET_CONVERSATION_TIMEOUT_ID, this->conversation_timeout_,
                        [this]() { this->reset_conversation_id(); });
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
      this->streaming_before_response_ = this->start_with_detection_;
      if (this->start_with_detection_) {
        this->start_with_detection_ = false;
        // Waiting for the response would let live audio overwrite the buffered audio
        ESP_LOGD(TAG, "Streaming microphone");
        this->audio_mode_ = AUDIO_MODE_API;
        this->set_state_(State::STREAMING_MICROPHONE, State::STREAMING_MICROPHONE);
        this->set_timeout(WAKE_WORD_VERDICT_TIMEOUT_ID, this->wake_word_audio_timeout_, [this]() {
          ESP_LOGW(TAG, "Wake word was not accepted or rejected in time");
          this->request_stop();
          this->error_trigger_.trigger("wake-word-verification-timeout",
                                       "Wake word was not accepted or rejected in time");
        });
        break;
      }
#endif
      this->set_state_(State::STARTING_PIPELINE);
      break;
    }
    case State::STARTING_PIPELINE: {
      break;  // State changed when udp server port received
    }
    case State::STREAMING_MICROPHONE: {
      if (this->audio_mode_ == AUDIO_MODE_API) {
        this->stream_api_audio_();
      } else {
        // UDP (will eventually be deprecated)
        // Only the primary microphone channel is used
        while (true) {
          this->audio_source_->fill(0);
          size_t available = this->audio_source_->available();
          if (available == 0) {
            break;
          }
          if (!this->udp_socket_running_) {
            if (!this->start_udp_socket_()) {
              this->set_state_(State::STOP_MICROPHONE, State::IDLE);
              break;
            }
          }
          this->socket_->sendto(this->audio_source_->data(), available, 0, (struct sockaddr *) &this->dest_addr_,
                                sizeof(this->dest_addr_));
          this->audio_source_->consume(available);
        }
      }  // audio mode
      break;
    }
    case State::STOP_MICROPHONE: {
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
      if (this->wake_word_audio_buffering_) {
        this->set_state_(this->desired_state_);
        break;
      }
#endif
      // Check both microphone channels
      bool is_running = this->mic_source_->is_running();
      bool is_running2 = false;
      if (this->mic_source2_) {
        is_running2 = this->mic_source2_->is_running();
      }
      if (is_running || is_running2) {
        if (is_running) {
          this->mic_source_->stop();
        }
        if (is_running2) {
          this->mic_source2_->stop();
        }
        this->set_state_(State::STOPPING_MICROPHONE);
      } else {
        this->set_state_(this->desired_state_);
      }
      break;
    }
    case State::STOPPING_MICROPHONE: {
      // Check both microphone channels
      bool is_stopped = this->mic_source_->is_stopped();
      bool is_stopped2 = true;
      if (this->mic_source2_) {
        is_stopped2 = this->mic_source2_->is_stopped();
      }
      if (is_stopped && is_stopped2) {
        this->set_state_(this->desired_state_);
      }
      break;
    }
    case State::AWAITING_RESPONSE: {
      break;  // State changed by events
    }
    case State::STREAMING_RESPONSE: {
      bool playing = false;
#ifdef USE_SPEAKER
      if (this->speaker_ != nullptr) {
        ssize_t received_len = 0;
        if (this->audio_mode_ == AUDIO_MODE_UDP) {
          if (this->speaker_buffer_index_ + RECEIVE_SIZE < SPEAKER_BUFFER_SIZE) {
            received_len = this->socket_->read(this->speaker_buffer_ + this->speaker_buffer_index_, RECEIVE_SIZE);
            if (received_len > 0) {
              this->speaker_buffer_index_ += received_len;
              this->speaker_buffer_size_ += received_len;
              this->speaker_bytes_received_ += received_len;
            }
          } else {
            ESP_LOGD(TAG, "Receive buffer full");
          }
        }
        // Build a small buffer of audio before sending to the speaker
        bool end_of_stream = this->stream_ended_ && (this->audio_mode_ == AUDIO_MODE_API || received_len < 0);
        if (this->speaker_bytes_received_ > RECEIVE_SIZE * 4 || end_of_stream)
          this->write_speaker_();
        if (this->wait_for_stream_end_) {
          this->cancel_timeout(PLAYBACK_TIMEOUT_ID);
          if (end_of_stream) {
            ESP_LOGD(TAG, "End of audio stream received");
            this->cancel_timeout(SPEAKER_IDLE_TIMEOUT_ID);
            this->set_state_(State::RESPONSE_FINISHED, State::RESPONSE_FINISHED);
          }
          break;  // We dont want to timeout here as the STREAM_END event will take care of that.
        }
        playing = this->speaker_->is_running();
      }
#endif
#ifdef USE_MEDIA_PLAYER
      if (this->media_player_ != nullptr) {
        playing = (this->media_player_response_state_ == MediaPlayerResponseState::PLAYING);

        if (this->media_player_response_state_ == MediaPlayerResponseState::FINISHED) {
          this->media_player_response_state_ = MediaPlayerResponseState::IDLE;
          this->cancel_timeout(PLAYBACK_TIMEOUT_ID);
          ESP_LOGD(TAG, "Announcement finished playing");
          this->set_state_(State::RESPONSE_FINISHED, State::RESPONSE_FINISHED);

          api::VoiceAssistantAnnounceFinished msg;
          msg.success = true;
          if (!this->api_client_->send_message(msg)) {
            API_LOG_MSG_DROPPED(TAG, "Announce-finished");
          }
          break;
        }
      }
#endif
      if (playing) {
        // Playback is running: short watchdog against a stalled player.
        this->start_playback_timeout_(PLAYBACK_STALL_TIMEOUT_MS);
      }
      break;
    }
    case State::RESPONSE_FINISHED: {
#ifdef USE_SPEAKER
      if (this->speaker_ != nullptr) {
        if (this->speaker_buffer_size_ > 0) {
          this->write_speaker_();
          break;
        }
        if (this->speaker_->has_buffered_data() || this->speaker_->is_running()) {
          break;
        }
        ESP_LOGD(TAG, "Speaker has finished outputting all audio");
        this->speaker_->stop();
        this->cancel_timeout(SPEAKER_IDLE_TIMEOUT_ID);
        this->cancel_timeout(PLAYBACK_TIMEOUT_ID);

        this->clear_buffers_();

        this->wait_for_stream_end_ = false;
        this->stream_ended_ = false;

        this->tts_stream_end_trigger_.trigger();
      }
#endif
#ifdef USE_MEDIA_PLAYER
      // Counterpart to the speaker checks above: while the media player is
      // still announcing our response, the microphone must stay shut, otherwise
      // the device records its own response and answers it. Only our own
      // response counts; an unrelated announcement does not hold this state.
      if ((this->media_player_ != nullptr) &&
          (this->media_player_response_state_ == MediaPlayerResponseState::PLAYING)) {
        break;
      }
      // The start timeout fired before playback began: skip the follow-up turn, so a late start
      // cannot play into an open microphone.
      if ((this->media_player_ != nullptr) &&
          (this->media_player_response_state_ == MediaPlayerResponseState::URL_SENT)) {
        this->set_state_(State::IDLE, State::IDLE);
        break;
      }
#endif
      if (this->continue_conversation_) {
        this->set_state_(State::START_MICROPHONE, State::START_PIPELINE);
      } else {
        this->set_state_(State::IDLE, State::IDLE);
      }
      break;
    }
    default:
      break;
  }
}

#ifdef USE_SPEAKER
void VoiceAssistant::write_speaker_() {
  if ((this->speaker_ != nullptr) && (this->speaker_buffer_ != nullptr)) {
    if (this->speaker_buffer_size_ > 0) {
      size_t write_chunk = std::min<size_t>(this->speaker_buffer_size_, 4 * 1024);
      size_t written = this->speaker_->play(this->speaker_buffer_, write_chunk);
      if (written > 0) {
        memmove(this->speaker_buffer_, this->speaker_buffer_ + written, this->speaker_buffer_size_ - written);
        this->speaker_buffer_size_ -= written;
        this->speaker_buffer_index_ -= written;
        this->set_timeout(SPEAKER_IDLE_TIMEOUT_ID, 5000, [this]() { this->speaker_->stop(); });
      } else {
        ESP_LOGV(TAG, "Speaker buffer full, trying again next loop");
      }
    }
  }
}
#endif

void VoiceAssistant::client_subscription(api::APIConnection *client, bool subscribe, uint32_t flags) {
  if (!subscribe) {
    if (this->api_client_ == nullptr || client != this->api_client_) {
      ESP_LOGE(TAG, "Client attempting to unsubscribe that is not the current API Client");
      return;
    }
    this->api_client_ = nullptr;
    // on_client_connected re-arms the wake word, so a pipeline cut off by the disconnect fires no on_end
    this->end_pending_ = false;
    this->end_run_();
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
    this->wake_word_audio_requested_ = false;
#endif
    this->client_disconnected_trigger_.trigger();
    return;
  }

  if (this->api_client_ != nullptr) {
    char current_peername[socket::SOCKADDR_STR_LEN];
    char new_peername[socket::SOCKADDR_STR_LEN];
    ESP_LOGE(TAG,
             "Multiple API Clients attempting to connect to Voice Assistant\n"
             "  Current client: %s (%s)\n"
             "  New client: %s (%s)",
             this->api_client_->get_name(), this->api_client_->get_peername_to(current_peername), client->get_name(),
             client->get_peername_to(new_peername));
    return;
  }

  this->api_client_ = client;
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
  this->wake_word_audio_requested_ = (flags & api::enums::VOICE_ASSISTANT_SUBSCRIBE_WAKE_WORD_AUDIO) != 0;
  ESP_LOGD(TAG, "Wake word audio %s",
           this->wake_word_audio_requested_ ? LOG_STR_LITERAL("requested") : LOG_STR_LITERAL("not requested"));
  // So is_wake_word_audio_active() reflects a failed allocation in on_client_connected
  this->update_wake_word_audio_();
#endif
  this->client_connected_trigger_.trigger();
}

// Indexed by State
PROGMEM_STRING_TABLE(StateStrings, "IDLE", "START_MICROPHONE", "STARTING_MICROPHONE", "WAIT_FOR_VAD", "WAITING_FOR_VAD",
                     "START_PIPELINE", "STARTING_PIPELINE", "STREAMING_MICROPHONE", "STOP_MICROPHONE",
                     "STOPPING_MICROPHONE", "AWAITING_RESPONSE", "STREAMING_RESPONSE", "RESPONSE_FINISHED", "UNKNOWN");

#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
static bool is_microphone_streaming_state(State state) {
  return (state == State::START_PIPELINE) || (state == State::STARTING_PIPELINE) ||
         (state == State::STREAMING_MICROPHONE);
}
#endif

void VoiceAssistant::set_state_(State state) {
  State old_state = this->state_;
  this->state_ = state;
  ESP_LOGD(TAG, "State changed from %s to %s", LOG_STR_ARG(StateStrings::get_log_str(old_state)),
           LOG_STR_ARG(StateStrings::get_log_str(state)));
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
  if (this->wake_word_audio_buffering_ && is_microphone_streaming_state(old_state) &&
      !is_microphone_streaming_state(state)) {
    this->end_wake_word_audio_stream_();
  }
#endif
  // Fire on_end now, or once RUN_END or its timeout arrives if Home Assistant's run is still open
  if (state == State::IDLE && this->end_pending_) {
    if (this->run_active_) {
      this->set_timeout(RUN_END_TIMEOUT_ID, RUN_END_TIMEOUT_MS, [this]() { this->end_session_(); });
    } else {
      this->end_session_();
    }
  }
}

void VoiceAssistant::end_run_() {
  this->run_active_ = false;
  this->cancel_timeout(RUN_END_TIMEOUT_ID);
}

void VoiceAssistant::end_session_() {
  if (!this->end_pending_)
    return;
  this->end_pending_ = false;
  // The client can unsubscribe before the deferred trigger runs
  this->defer([this]() {
    if (this->api_client_ != nullptr)
      this->end_trigger_.trigger();
  });
}

void VoiceAssistant::set_state_(State state, State desired_state) {
  this->set_state_(state);
  this->desired_state_ = desired_state;
  ESP_LOGD(TAG, "Desired state set to %s", LOG_STR_ARG(StateStrings::get_log_str(desired_state)));
}

void VoiceAssistant::set_state_after_mic_stop_(State state) {
  if (this->state_ == State::STOP_MICROPHONE || this->state_ == State::STOPPING_MICROPHONE) {
    // loop() moves to the desired state once the microphone has stopped
    this->desired_state_ = state;
    ESP_LOGD(TAG, "Desired state set to %s", LOG_STR_ARG(StateStrings::get_log_str(state)));
  } else if (state != this->state_) {
    this->set_state_(state, state);
  }
}

void VoiceAssistant::failed_to_start() {
  ESP_LOGE(TAG, "Failed to start server. See Home Assistant logs for more details.");
  this->error_trigger_.trigger("failed-to-start", "Failed to start server. See Home Assistant logs for more details.");
  this->set_state_(State::STOP_MICROPHONE, State::IDLE);
}

void VoiceAssistant::start_streaming() {
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
  if (this->streaming_before_response_) {
    this->streaming_before_response_ = false;
    return;
  }
#endif
  if (this->state_ != State::STARTING_PIPELINE) {
    this->signal_stop_();
    return;
  }

  ESP_LOGD(TAG, "Client started, streaming microphone");
  this->audio_mode_ = AUDIO_MODE_API;

  // Both microphone channels
  if (this->mic_source_->is_running() && (!this->mic_source2_ || this->mic_source2_->is_running())) {
    this->set_state_(State::STREAMING_MICROPHONE, State::STREAMING_MICROPHONE);
  } else {
    this->set_state_(State::START_MICROPHONE, State::STREAMING_MICROPHONE);
  }
}

void VoiceAssistant::start_streaming(struct sockaddr_storage *addr, uint16_t port) {
  if (this->state_ != State::STARTING_PIPELINE) {
    this->signal_stop_();
    return;
  }

  ESP_LOGD(TAG, "Client started, streaming microphone");
  this->audio_mode_ = AUDIO_MODE_UDP;

  if (this->mic_source2_ != nullptr) {
    ESP_LOGW(TAG, "UDP audio mode does not support a second microphone channel; only the primary will be streamed");
  }

  memcpy(&this->dest_addr_, addr, sizeof(this->dest_addr_));
  switch (this->dest_addr_.ss_family) {
#if USE_NETWORK_IPV4
    case AF_INET:
      ((struct sockaddr_in *) &this->dest_addr_)->sin_port = htons(port);
      break;
#endif
#if LWIP_IPV6
    case AF_INET6:
      ((struct sockaddr_in6 *) &this->dest_addr_)->sin6_port = htons(port);
      break;
#endif
    default:
      ESP_LOGW(TAG, "Unknown address family: %d", this->dest_addr_.ss_family);
      return;
  }

  // Only primary microphone channel over UDP
  if (this->mic_source_->is_running()) {
    this->set_state_(State::STREAMING_MICROPHONE, State::STREAMING_MICROPHONE);
  } else {
    this->set_state_(State::START_MICROPHONE, State::STREAMING_MICROPHONE);
  }
}

void VoiceAssistant::request_start(bool continuous, bool silence_detection) {
  if (this->api_client_ == nullptr) {
    ESP_LOGE(TAG, "No API client connected");
    this->set_state_(State::IDLE, State::IDLE);
    this->continuous_ = false;
    return;
  }
  if (this->state_ == State::IDLE) {
    this->continuous_ = continuous;
    this->silence_detection_ = silence_detection;
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
    this->start_with_detection_ = this->wake_word_audio_buffering_ && (this->detection_.detected_at != 0) &&
                                  ((millis() - this->detection_.detected_at) <= WAKE_WORD_DETECTION_MAX_AGE_MS);
    if (!this->start_with_detection_) {
      this->detection_.detected_at = 0;
    }
#endif

    this->set_state_(State::START_MICROPHONE, State::START_PIPELINE);
  }
}

void VoiceAssistant::request_stop() {
  this->continuous_ = false;
  this->continue_conversation_ = false;
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
  this->start_with_detection_ = false;
  this->detection_.detected_at = 0;
  this->clear_wake_word_verdict_();
#endif

  switch (this->state_) {
    case State::IDLE:
      break;
    case State::START_MICROPHONE:
    case State::STARTING_MICROPHONE:
    case State::WAIT_FOR_VAD:
    case State::WAITING_FOR_VAD:
    case State::START_PIPELINE:
      this->set_state_(State::STOP_MICROPHONE, State::IDLE);
      break;
    case State::STARTING_PIPELINE:
    case State::STREAMING_MICROPHONE:
      this->signal_stop_();
      this->set_state_(State::STOP_MICROPHONE, State::IDLE);
      break;
    case State::STOP_MICROPHONE:
    case State::STOPPING_MICROPHONE:
      // A response queued behind the microphone shutdown is cancelled like a playing one and keeps its
      // state, so it finishes through the same path (playback timeout, stream end) once the microphone
      // has stopped instead of leaving those behind for the next request
      if (this->desired_state_ == State::STREAMING_RESPONSE) {
        this->cancel_response_();
      } else {
        this->set_state_after_mic_stop_(State::IDLE);
      }
      break;
    case State::AWAITING_RESPONSE:
      this->signal_stop_();
      break;
    case State::STREAMING_RESPONSE:
      this->cancel_response_();
      break;
    case State::RESPONSE_FINISHED:
#ifdef USE_MEDIA_PLAYER
      // loop() holds this state while our response is still being announced;
      // stop it the same way STREAMING_RESPONSE does.
      if ((this->media_player_ != nullptr) &&
          (this->media_player_response_state_ == MediaPlayerResponseState::PLAYING)) {
        this->cancel_response_();
      }
#endif
      break;  // Let the incoming audio stream finish then it will go to idle.
  }
}

void VoiceAssistant::cancel_response_() {
#ifdef USE_MEDIA_PLAYER
  // Stop any ongoing media player announcement
  if (this->media_player_ != nullptr) {
    this->media_player_->make_call()
        .set_command(media_player::MEDIA_PLAYER_COMMAND_STOP)
        .set_announcement(true)
        .perform();
    if (this->media_player_response_state_ == MediaPlayerResponseState::URL_SENT) {
      // Playback never started, so no media player state change will finish the response.
      // Finish it now instead of waiting for the playback start timeout.
      ESP_LOGD(TAG, "Response stopped before playback started");
      this->media_player_response_state_ = MediaPlayerResponseState::FINISHED;
    }
  }
  if (this->started_streaming_tts_) {
    // Haven't reached the TTS_END stage, so send the stop signal to HA.
    this->signal_stop_();
  }
#endif
}

void VoiceAssistant::signal_stop_() {
  memset(&this->dest_addr_, 0, sizeof(this->dest_addr_));
  if (this->api_client_ == nullptr) {
    return;
  }
  ESP_LOGD(TAG, "Signaling stop");
  api::VoiceAssistantRequest msg;
  msg.start = false;
  if (!this->api_client_->send_message(msg)) {
    API_LOG_MSG_DROPPED(TAG, "Stop request");
  }
}

void VoiceAssistant::start_playback_timeout_(uint32_t timeout_ms) {
  this->set_timeout(PLAYBACK_TIMEOUT_ID, timeout_ms, [this]() {
    this->cancel_timeout(SPEAKER_IDLE_TIMEOUT_ID);
    this->set_state_(State::RESPONSE_FINISHED, State::RESPONSE_FINISHED);

    if (this->api_client_ == nullptr)
      return;
    api::VoiceAssistantAnnounceFinished msg;
    msg.success = true;
    if (!this->api_client_->send_message(msg)) {
      API_LOG_MSG_DROPPED(TAG, "Announce-finished");
    }
  });
}

void VoiceAssistant::on_event(const api::VoiceAssistantEventResponse &msg) {
  ESP_LOGD(TAG, "Event Type: %" PRId32, msg.event_type);
  switch (msg.event_type) {
    case api::enums::VOICE_ASSISTANT_RUN_START:
      ESP_LOGD(TAG, "Assist Pipeline running");
      // Home Assistant sends RUN_END only for a run it sent RUN_START for. A local abort before RUN_START
      // fires on_end at once, so a late RUN_START/RUN_END can still end a pipeline that on_end starts.
      this->run_active_ = true;
#ifdef USE_MEDIA_PLAYER
      this->started_streaming_tts_ = false;
      for (const auto &arg : msg.data) {
        if (arg.name == "url") {
          this->tts_response_url_ = arg.value;
        }
      }
#endif
      this->defer([this]() { this->start_trigger_.trigger(); });
      break;
    case api::enums::VOICE_ASSISTANT_WAKE_WORD_START:
      break;
    case api::enums::VOICE_ASSISTANT_WAKE_WORD_END: {
      ESP_LOGD(TAG, "Wake word detected");
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
      this->clear_wake_word_verdict_();
#endif
      this->defer([this]() { this->wake_word_detected_trigger_.trigger(); });
      break;
    }
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
    case api::enums::VOICE_ASSISTANT_WAKE_WORD_REJECTED: {
      ESP_LOGD(TAG, "Wake word rejected");
      this->clear_wake_word_verdict_();
      if ((this->state_ == State::STARTING_PIPELINE) || (this->state_ == State::STREAMING_MICROPHONE)) {
        this->set_state_(State::STOP_MICROPHONE, State::IDLE);
      }
      this->defer([this]() { this->wake_word_rejected_trigger_.trigger(); });
      break;
    }
#endif
    case api::enums::VOICE_ASSISTANT_STT_START:
      ESP_LOGD(TAG, "STT started");
      this->defer([this]() { this->listening_trigger_.trigger(); });
      break;
    case api::enums::VOICE_ASSISTANT_STT_END: {
      // Providers that detect the end of speech themselves send no STT_VAD_END, so stop the microphone here
      // if that event didn't already
      if (this->state_ == State::STREAMING_MICROPHONE) {
        this->set_state_(State::STOP_MICROPHONE, State::AWAITING_RESPONSE);
      }
      std::string text;
      for (const auto &arg : msg.data) {
        if (arg.name == "text") {
          text = arg.value;
        }
      }
      if (text.empty()) {
        ESP_LOGW(TAG, "No text in STT_END event");
        return;
      } else if (text.length() > 500) {
        text.resize(497);
        text += "...";
      }
      ESP_LOGD(TAG, "Speech recognised as: \"%s\"", text.c_str());
      this->defer([this, text]() { this->stt_end_trigger_.trigger(text); });
      break;
    }
    case api::enums::VOICE_ASSISTANT_INTENT_START:
      ESP_LOGD(TAG, "Intent started");
      this->defer([this]() { this->intent_start_trigger_.trigger(); });
      break;
    case api::enums::VOICE_ASSISTANT_INTENT_PROGRESS: {
      ESP_LOGD(TAG, "Intent progress");
      std::string tts_url_for_trigger;
#ifdef USE_MEDIA_PLAYER
      if (this->media_player_ != nullptr) {
        for (const auto &arg : msg.data) {
          if ((arg.name == "tts_start_streaming") && (arg.value == "1") && !this->tts_response_url_.empty()) {
            this->media_player_response_state_ = MediaPlayerResponseState::URL_SENT;

            this->media_player_->make_call().set_media_url(this->tts_response_url_).set_announcement(true).perform();

            this->started_streaming_tts_ = true;
            this->start_playback_timeout_(this->tts_playback_start_timeout_);

            tts_url_for_trigger = this->tts_response_url_;
            this->tts_response_url_.clear();  // Reset streaming URL
            this->set_state_after_mic_stop_(State::STREAMING_RESPONSE);
          }
        }
      }
#endif
      this->defer([this, tts_url_for_trigger]() { this->intent_progress_trigger_.trigger(tts_url_for_trigger); });
      break;
    }
    case api::enums::VOICE_ASSISTANT_INTENT_END: {
      for (const auto &arg : msg.data) {
        if (arg.name == "conversation_id") {
          this->conversation_id_ = arg.value;
        } else if (arg.name == "continue_conversation") {
          this->continue_conversation_ = (arg.value == "1");
        }
      }
      this->defer([this]() { this->intent_end_trigger_.trigger(); });
      break;
    }
    case api::enums::VOICE_ASSISTANT_TTS_START: {
      std::string text;
      for (const auto &arg : msg.data) {
        if (arg.name == "text") {
          text = arg.value;
        }
      }
      if (text.empty()) {
        ESP_LOGW(TAG, "No text in TTS_START event");
        return;
      }
      if (text.length() > 500) {
        text.resize(497);
        text += "...";
      }
      ESP_LOGD(TAG, "Response: \"%s\"", text.c_str());
      this->defer([this, text]() {
        this->tts_start_trigger_.trigger(text);
#ifdef USE_SPEAKER
        if (this->speaker_ != nullptr) {
          this->speaker_->start();
        }
#endif
      });
      break;
    }
    case api::enums::VOICE_ASSISTANT_TTS_END: {
      std::string url;
      for (const auto &arg : msg.data) {
        if (arg.name == "url") {
          url = arg.value;
        }
      }
      if (url.empty()) {
        ESP_LOGW(TAG, "No url in TTS_END event");
        return;
      }
      ESP_LOGD(TAG, "Response URL: \"%s\"", url.c_str());
      this->defer([this, url]() {
#ifdef USE_MEDIA_PLAYER
        if ((this->media_player_ != nullptr) && (!this->started_streaming_tts_)) {
          this->media_player_response_state_ = MediaPlayerResponseState::URL_SENT;

          this->media_player_->make_call().set_media_url(url).set_announcement(true).perform();

          this->start_playback_timeout_(this->tts_playback_start_timeout_);
        }
        this->started_streaming_tts_ = false;  // Helps indicate reaching the TTS_END stage
#endif
        this->tts_end_trigger_.trigger(url);
      });
      // The intent progress stage may already have moved to streaming response
      this->set_state_after_mic_stop_(this->local_output_ ? State::STREAMING_RESPONSE : State::IDLE);
      break;
    }
    case api::enums::VOICE_ASSISTANT_RUN_END: {
      ESP_LOGD(TAG, "Assist Pipeline ended");
      this->end_run_();
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
      this->clear_wake_word_verdict_();
#endif
      if ((this->state_ == State::START_PIPELINE) || (this->state_ == State::STARTING_PIPELINE) ||
          (this->state_ == State::STREAMING_MICROPHONE)) {
        // Microphone is running, stop it
        this->set_state_(State::STOP_MICROPHONE, State::IDLE);
      } else if (this->state_ == State::AWAITING_RESPONSE) {
        // No TTS start event ("nevermind")
        this->set_state_(State::IDLE, State::IDLE);
      } else if (this->desired_state_ == State::AWAITING_RESPONSE) {
        // No TTS start event while the microphone is still stopping
        this->set_state_after_mic_stop_(State::IDLE);
      }
      this->end_session_();
      break;
    }
    case api::enums::VOICE_ASSISTANT_ERROR: {
      std::string code;
      std::string message;
      for (const auto &arg : msg.data) {
        if (arg.name == "code") {
          code = arg.value;
        } else if (arg.name == "message") {
          message = arg.value;
        }
      }
      if (code == "wake-word-timeout" || code == "wake_word_detection_aborted" || code == "no_wake_word") {
        // Don't change state here since either the "tts-end" or "run-end" events will do it.
        return;
      } else if (code == "wake-provider-missing" || code == "wake-engine-missing") {
        // Wake word is not set up or not ready on Home Assistant so stop and do not retry until user starts again.
        this->defer([this, code, message]() {
          this->request_stop();
          this->error_trigger_.trigger(code, message);
        });
        return;
      }
      ESP_LOGE(TAG, "Error: %s - %s", code.c_str(), message.c_str());
#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
      this->clear_wake_word_verdict_();
#endif
      if (this->state_ != State::IDLE) {
        this->signal_stop_();
        this->set_state_(State::STOP_MICROPHONE, State::IDLE);
      }
      this->defer([this, code, message]() { this->error_trigger_.trigger(code, message); });
      break;
    }
    case api::enums::VOICE_ASSISTANT_TTS_STREAM_START: {
#ifdef USE_SPEAKER
      if (this->speaker_ != nullptr) {
        this->wait_for_stream_end_ = true;
        ESP_LOGD(TAG, "TTS stream start");
        this->defer([this] { this->tts_stream_start_trigger_.trigger(); });
      }
#endif
      break;
    }
    case api::enums::VOICE_ASSISTANT_TTS_STREAM_END: {
#ifdef USE_SPEAKER
      if (this->speaker_ != nullptr) {
        this->stream_ended_ = true;
        ESP_LOGD(TAG, "TTS stream end");
      }
#endif
      break;
    }
    case api::enums::VOICE_ASSISTANT_STT_VAD_START:
      ESP_LOGD(TAG, "Starting STT by VAD");
      this->defer([this]() { this->stt_vad_start_trigger_.trigger(); });
      break;
    case api::enums::VOICE_ASSISTANT_STT_VAD_END:
      ESP_LOGD(TAG, "STT by VAD end");
      this->set_state_(State::STOP_MICROPHONE, State::AWAITING_RESPONSE);
      this->defer([this]() { this->stt_vad_end_trigger_.trigger(); });
      break;
    default:
      ESP_LOGD(TAG, "Unhandled event type: %" PRId32, msg.event_type);
      break;
  }
}

void VoiceAssistant::on_audio(const api::VoiceAssistantAudio &msg) {
#ifdef USE_SPEAKER  // We should never get to this function if there is no speaker anyway
  if ((this->speaker_ != nullptr) && (this->speaker_buffer_ != nullptr)) {
    if (this->speaker_buffer_index_ + msg.data_len <= SPEAKER_BUFFER_SIZE) {
      memcpy(this->speaker_buffer_ + this->speaker_buffer_index_, msg.data, msg.data_len);
      this->speaker_buffer_index_ += msg.data_len;
      this->speaker_buffer_size_ += msg.data_len;
      this->speaker_bytes_received_ += msg.data_len;
      this->write_speaker_();
      ESP_LOGV(TAG, "Received audio: %u bytes from API", msg.data_len);
    } else {
      ESP_LOGE(TAG, "Cannot receive audio, buffer is full");
    }
  }
#endif
}

void VoiceAssistant::on_timer_event(const api::VoiceAssistantTimerEventResponse &msg) {
  // Find existing timer or add a new one
  auto it = this->timers_.begin();
  for (; it != this->timers_.end(); ++it) {
    if (it->id == msg.timer_id)
      break;
  }
  if (it == this->timers_.end()) {
    this->timers_.push_back({});
    it = this->timers_.end() - 1;
  }
  it->id = msg.timer_id;
  it->name = msg.name;
  it->total_seconds = msg.total_seconds;
  it->seconds_left = msg.seconds_left;
  it->is_active = msg.is_active;

  char timer_buf[Timer::TO_STR_BUFFER_SIZE];
  ESP_LOGD(TAG,
           "Timer Event\n"
           "  Type: %" PRId32 "\n"
           "  %s",
           msg.event_type, it->to_str(timer_buf));

  switch (msg.event_type) {
    case api::enums::VOICE_ASSISTANT_TIMER_STARTED:
      this->timer_started_trigger_.trigger(*it);
      break;
    case api::enums::VOICE_ASSISTANT_TIMER_UPDATED:
      this->timer_updated_trigger_.trigger(*it);
      break;
    case api::enums::VOICE_ASSISTANT_TIMER_CANCELLED:
      this->timer_cancelled_trigger_.trigger(*it);
      this->timers_.erase(it);
      break;
    case api::enums::VOICE_ASSISTANT_TIMER_FINISHED:
      this->timer_finished_trigger_.trigger(*it);
      this->timers_.erase(it);
      break;
  }

  if (this->timers_.empty()) {
    this->cancel_interval(TIMER_TICK_INTERVAL_ID);
    this->timer_tick_running_ = false;
  } else if (!this->timer_tick_running_) {
    this->set_interval(TIMER_TICK_INTERVAL_ID, 1000, [this]() { this->timer_tick_(); });
    this->timer_tick_running_ = true;
  }
}

void VoiceAssistant::timer_tick_() {
  for (auto &timer : this->timers_) {
    if (timer.is_active && timer.seconds_left > 0) {
      timer.seconds_left--;
    }
  }
  this->timer_tick_trigger_.trigger(this->timers_);
}

void VoiceAssistant::on_announce(const api::VoiceAssistantAnnounceRequest &msg) {
#ifdef USE_MEDIA_PLAYER
  if (this->media_player_ != nullptr) {
    this->tts_start_trigger_.trigger(msg.text);

    this->media_player_response_state_ = MediaPlayerResponseState::URL_SENT;

    if (!msg.preannounce_media_id.empty()) {
      this->media_player_->make_call().set_media_url(msg.preannounce_media_id).set_announcement(true).perform();
    }
    // Enqueueing a URL with an empty playlist will still play the file immediately
    this->media_player_->make_call()
        .set_command(media_player::MEDIA_PLAYER_COMMAND_ENQUEUE)
        .set_media_url(msg.media_id)
        .set_announcement(true)
        .perform();
    this->continue_conversation_ = msg.start_conversation;

    // Waiting for playback to start here too, not for it to finish.
    this->start_playback_timeout_(this->tts_playback_start_timeout_);

    if (this->continuous_) {
      this->set_state_(State::STOP_MICROPHONE, State::STREAMING_RESPONSE);
    } else {
      this->set_state_(State::STREAMING_RESPONSE, State::STREAMING_RESPONSE);
    }

    this->tts_end_trigger_.trigger(msg.media_id);
    this->end_trigger_.trigger();
  }
#endif
}

void VoiceAssistant::on_set_configuration(const std::vector<std::string> &active_wake_words) {
#ifdef USE_MICRO_WAKE_WORD
  if (this->micro_wake_word_) {
    // Disable every wake word first. disable() persists the state for runtime models via the unified pref path.
    for (auto &model : this->micro_wake_word_->get_wake_words()) {
      model->disable();
    }

#ifdef USE_VOICE_ASSISTANT_RUNTIME_MODEL
    // Reset the optimistic pending list, so it tracks the most recent request only.
    this->pending_active_wake_words_.clear();

    // Evict runtime (downloaded) models that are no longer active, freeing their PSRAM buffer immediately
    // rather than leaving it resident behind a merely-disabled model. Compiled-in models are only disabled
    // (above); switching back to an evicted model re-downloads it. get_runtime_model_ids() returns a copy,
    // so removing while iterating is safe.
    for (const auto &id : this->micro_wake_word_->get_runtime_model_ids()) {
      if (std::find(active_wake_words.begin(), active_wake_words.end(), id) == active_wake_words.end() &&
          !this->micro_wake_word_->remove_runtime_model(id)) {
        // The model stays loaded (but disabled) until a later request manages to unload it.
        ESP_LOGW(TAG, "Could not unload runtime model %s; its memory stays in use for now", id.c_str());
      }
    }

    // Release the slot of every wake word Home Assistant did not ask for, so what is stored is what it wants.
    for (size_t slot = 0; slot < RUNTIME_WAKE_WORD_SLOTS; slot++) {
      const char *slot_id = this->runtime_wake_word_slots_.ids[slot];
      if (slot_id[0] != '\0' &&
          std::find(active_wake_words.begin(), active_wake_words.end(), slot_id) == active_wake_words.end()) {
        this->clear_runtime_slot_(slot);
      }
    }
#endif

    // Enable the requested wake words.
    for (const auto &ww_id : active_wake_words) {
      // Already loaded (compiled or previously downloaded) enable() persists the state.
      if (auto *model = this->micro_wake_word_->get_model_by_id(ww_id)) {
        // get_model_by_id does not filter internal-only models, but the disable loop above iterates
        // get_wake_words(), which does. Enabling one here would leave it stuck on until a reboot.
        if (model->get_internal_only()) {
          ESP_LOGW(TAG, "Ignoring request to enable internal-only wake word: %s", ww_id.c_str());
          continue;
        }
        model->enable();
        ESP_LOGD(TAG, "Enabled wake word: %s (id=%s)", model->get_wake_word().c_str(), model->get_id().c_str());
        continue;
      }

#ifdef USE_VOICE_ASSISTANT_RUNTIME_MODEL
      // Not loaded, so it must be an external model we can download.
      CachedExternalWakeWord *cached = this->find_cached_wake_word_(ww_id);
      if (cached == nullptr) {
        ESP_LOGE(TAG, "Unknown wake word ID: %s", ww_id.c_str());
        continue;
      }
      // Reserve the slot that will remember this choice before the download starts: the model is built
      // against the slot's preference key, so without one there is nowhere to record that it is on.
      if (this->claim_runtime_slot_(ww_id) == RUNTIME_WAKE_WORD_SLOTS) {
        ESP_LOGE(TAG, "Cannot activate %s: both runtime wake word slots are in use", ww_id.c_str());
        continue;
      }
      if (!this->is_wake_word_pending_(ww_id)) {
        ESP_LOGD(TAG, "Queuing download for wake word %s", ww_id.c_str());
        this->model_download_queue_.push_back(*cached);     // copy: the task holds its own entries
        this->pending_active_wake_words_.push_back(ww_id);  // report active until the load resolves
      }
#else
      ESP_LOGE(TAG, "Unknown wake word ID: %s (runtime model loading not enabled)", ww_id.c_str());
#endif
    }

#ifdef USE_VOICE_ASSISTANT_RUNTIME_MODEL
    this->try_start_model_load_task_();
#endif
  }
#endif
};

const Configuration &VoiceAssistant::get_configuration(
    const std::vector<api::VoiceAssistantExternalWakeWord> &external_wake_words) {
  this->config_.available_wake_words.clear();
  this->config_.active_wake_words.clear();

#ifdef USE_MICRO_WAKE_WORD
  if (this->micro_wake_word_) {
    this->config_.max_active_wake_words = 1;

#ifdef USE_VOICE_ASSISTANT_RUNTIME_MODEL
    // Rebuild the external wake word cache from this request (drops entries HA no longer advertises).
    this->cache_external_wake_words_(external_wake_words);

    this->remove_stale_runtime_models_();

    this->restore_runtime_models_();
#endif

    // Add built-in wake words (already loaded models)
    for (auto &model : this->micro_wake_word_->get_wake_words()) {
      if (model->is_enabled()) {
        this->config_.active_wake_words.push_back(model->get_id());
      }

      WakeWord wake_word;
      wake_word.id = model->get_id();
      wake_word.wake_word = model->get_wake_word();
      for (const auto &lang : model->get_trained_languages()) {
        wake_word.trained_languages.push_back(lang);
      }
      this->config_.available_wake_words.push_back(std::move(wake_word));
    }

#ifdef USE_VOICE_ASSISTANT_RUNTIME_MODEL
    // Advertise cached external wake words that aren't already loaded (loaded ones are listed above).
    for (const auto &cached_ww : this->external_wake_words_cache_) {
      if (this->micro_wake_word_->get_model_by_id(cached_ww.id) != nullptr) {
        continue;
      }

      WakeWord wake_word;
      wake_word.id = cached_ww.id;
      wake_word.wake_word = cached_ww.wake_word;
      for (const auto &lang : cached_ww.trained_languages) {
        wake_word.trained_languages.push_back(lang);
      }
      this->config_.available_wake_words.push_back(std::move(wake_word));
    }

    // Optimistically include pending (queued but not yet loaded) wake words as active.
    for (const auto &pending_id : this->pending_active_wake_words_) {
      if (std::find(this->config_.active_wake_words.begin(), this->config_.active_wake_words.end(), pending_id) ==
          this->config_.active_wake_words.end()) {
        this->config_.active_wake_words.push_back(pending_id);
      }
    }
#endif
  } else {
#endif
    // No microWakeWord
    this->config_.max_active_wake_words = 0;
#ifdef USE_MICRO_WAKE_WORD
  }
#endif

  return this->config_;
};

#ifdef USE_VOICE_ASSISTANT_WAKE_WORD_AUDIO
void VoiceAssistant::update_wake_word_audio_() {
  const bool active = this->is_wake_word_audio_active();
  if (active == this->wake_word_audio_buffering_) {
    return;
  }

  if (active) {
    if (this->state_ != State::IDLE) {
      // Retried every loop, so the buffers are resized once the run ends
      return;
    }
    // Buffers left over from a run without wake word audio are too small
    this->deallocate_buffers_();
    if (!this->allocate_buffers_()) {
      // Detect wake words without verification rather than retry large allocations every loop
      ESP_LOGE(TAG, "Not enough memory for wake word audio");
      this->wake_word_audio_requested_ = false;
      return;
    }
    // The IDLE branch of loop() starts the microphone while microWakeWord runs
    ESP_LOGD(TAG, "Buffering wake word audio");
  } else {
    this->clear_wake_word_verdict_();
    if (this->state_ == State::IDLE) {
      this->mic_source_->stop();
      if (this->mic_source2_) {
        this->mic_source2_->stop();
      }
    }
    ESP_LOGD(TAG, "Stopped buffering wake word audio");
  }
  this->wake_word_audio_buffering_ = active;

#ifdef USE_MICRO_WAKE_WORD_VAD
  // The VAD model blocks true detections at the lower cutoffs
  this->micro_wake_word_->set_vad_enabled(!active);
#endif
}

void VoiceAssistant::clear_wake_word_verdict_() { this->cancel_timeout(WAKE_WORD_VERDICT_TIMEOUT_ID); }

void VoiceAssistant::end_wake_word_audio_stream_() {
  // A chunk still held by an audio source stops its ring buffer from replacing old audio
  if (this->audio_source_ != nullptr) {
    this->audio_source_->clear_buffered_data();
  }
  if (this->audio_source2_ != nullptr) {
    this->audio_source2_->clear_buffered_data();
  }
  this->clear_wake_word_verdict_();
}
#endif

#if defined(USE_MICRO_WAKE_WORD) && defined(USE_VOICE_ASSISTANT_RUNTIME_MODEL)
namespace {

// Background download task stack. TLS handshakes require a large stack.
constexpr uint32_t MODEL_LOAD_TASK_STACK_SIZE = 8192;
// Manifests are small JSON documents; reject anything implausibly large before allocating for it.
constexpr size_t MAX_MANIFEST_SIZE = 8192;
// Chunk size for streaming an HTTP body into its destination buffer.
constexpr size_t MODEL_DOWNLOAD_CHUNK_SIZE = 1024;
// Sanity bounds for the model parameters declared in the manifest.
constexpr size_t MAX_SLIDING_WINDOW_SIZE = 50;
constexpr size_t MAX_TENSOR_ARENA_SIZE = 1024 * 1024;
// A hex-encoded SHA256 is always 64 characters. Anything else cannot be parsed for comparison.
constexpr size_t SHA256_HEX_LENGTH = 64;
// Home Assistant sends its whole catalogue on every request, so bound what the device is willing to hold.
constexpr size_t MAX_EXTERNAL_WAKE_WORDS = 16;

// Verifies a buffer against an expected hex-encoded SHA256. A free function (not a method) so it can never
// read VoiceAssistant state, and so the hasher stays within a single stack frame as the hardware-accelerated
// SHA path requires.
bool verify_model_sha256(const uint8_t *data, size_t size, const std::string &expected_hex) {
  sha256::SHA256 hasher;
  hasher.init();
  hasher.add(data, size);
  hasher.calculate();
  if (hasher.equals_hex(expected_hex.c_str())) {
    return true;
  }
  char actual_hex[65];
  hasher.get_hex(actual_hex);
  ESP_LOGE(TAG, "Model hash mismatch: expected %s, got %s", expected_hex.c_str(), actual_hex);
  return false;
}

// Reads a full response body from the model download task. Mirrors http_request::http_read_fully, minus its
// App.feed_wdt() call: that helper is written for the main loop, and Application rate limits every watchdog
// feed through one shared timestamp while arch_feed_wdt() only resets the watchdog of the calling task. Feeding
// it from here would refresh that timestamp on every chunk, suppress the loop task's own reset for the whole
// download, and panic-reboot the device on a slow transfer. The ESP-IDF container still feeds the watchdog from
// read() where it is safe to, guarded by esp_task_wdt_status().
http_request::HttpReadResult http_read_fully_off_loop(http_request::HttpContainer *container, uint8_t *buffer,
                                                      size_t total_size, size_t chunk_size, uint32_t timeout_ms) {
  size_t read_index = 0;
  uint32_t last_data_time = millis();

  while (read_index < total_size) {
    int read_bytes_or_error = container->read(buffer + read_index, std::min(chunk_size, total_size - read_index));

    yield();

    auto result = http_request::http_read_loop_result(read_bytes_or_error, last_data_time, timeout_ms,
                                                      container->is_read_complete());
    if (result == http_request::HttpReadLoopResult::RETRY)
      continue;
    if (result == http_request::HttpReadLoopResult::COMPLETE)
      break;  // Server sent less data than requested, but the transfer is complete
    if (result == http_request::HttpReadLoopResult::ERROR)
      return {http_request::HttpReadStatus::ERROR, read_bytes_or_error};
    if (result == http_request::HttpReadLoopResult::TIMEOUT)
      return {http_request::HttpReadStatus::TIMEOUT, 0};

    read_index += read_bytes_or_error;
  }
  return {http_request::HttpReadStatus::OK, 0};
}

}  // namespace

void VoiceAssistant::cache_external_wake_words_(const std::vector<api::VoiceAssistantExternalWakeWord> &wake_words) {
  // Rebuild from scratch so entries HA no longer advertises drop out. In-flight downloads are unaffected: the
  // load task holds its own copies of the entries it is working on.
  this->external_wake_words_cache_.clear();
  for (const auto &ww : wake_words) {
    if (ww.model_type != "micro") {
      continue;  // microWakeWord only
    }
    // Without a usable hash the download can only ever fail verification, so reject the entry here rather
    // than spending the transfer and the model buffer first and reporting it as a hash mismatch.
    if (ww.model_hash.size() != SHA256_HEX_LENGTH) {
      // The StringRef points into the receive buffer and is not null-terminated, so bound the format by size.
      ESP_LOGW(TAG, "Ignoring external wake word %.*s: model_hash is missing or malformed",
               static_cast<int>(ww.id.size()), ww.id.c_str());
      continue;
    }
    // The id has to fit a slot, which is what remembers the user's choice across a reboot.
    if (ww.id.size() >= MAX_WAKE_WORD_ID_LENGTH) {
      ESP_LOGW(TAG, "Ignoring external wake word %.*s: id is longer than %zu characters",
               static_cast<int>(ww.id.size()), ww.id.c_str(), MAX_WAKE_WORD_ID_LENGTH - 1);
      continue;
    }
    if (this->external_wake_words_cache_.size() >= MAX_EXTERNAL_WAKE_WORDS) {
      ESP_LOGW(TAG, "Ignoring external wake word %.*s: already holding %zu", static_cast<int>(ww.id.size()),
               ww.id.c_str(), MAX_EXTERNAL_WAKE_WORDS);
      continue;
    }
    // Copy every StringRef into an owning string; the proto StringRefs point into the receive buffer and
    // dangle once this handler returns.
    CachedExternalWakeWord entry;
    entry.id = ww.id.str();
    entry.wake_word = ww.wake_word.str();
    entry.trained_languages = ww.trained_languages;
    entry.model_type = ww.model_type.str();
    entry.model_size = ww.model_size;
    entry.model_hash = ww.model_hash.str();
    entry.url = ww.url.str();
    ESP_LOGD(TAG, "Cached external wake word: %s (manifest: %s)", entry.id.c_str(), entry.url.c_str());
    this->external_wake_words_cache_.push_back(std::move(entry));
  }
}

void VoiceAssistant::remove_stale_runtime_models_() {
  // Runtime models whose wake word HA no longer advertises are unloaded entirely, freeing the interpreter,
  // arenas, and the PSRAM model buffer. The enabled preference is deliberately left alone: if HA ever
  // advertises the wake word again, restore_runtime_models_ re-downloads it in the state the user left it.
  for (const auto &id : this->micro_wake_word_->get_runtime_model_ids()) {
    if (this->find_cached_wake_word_(id) == nullptr && !this->micro_wake_word_->remove_runtime_model(id)) {
      // The inference task missed its pause handshake. The model stays loaded and keeps being advertised
      // until the next request tries again, so say so rather than leaving the log silent about it.
      ESP_LOGW(TAG, "Could not unload stale runtime model %s; retrying on the next configuration request", id.c_str());
    }
  }
}

void VoiceAssistant::restore_runtime_models_() {
  for (size_t slot = 0; slot < RUNTIME_WAKE_WORD_SLOTS; slot++) {
    const std::string id(this->runtime_wake_word_slots_.ids[slot]);
    if (id.empty()) {
      continue;
    }
    // Skip anything already loaded or already queued/downloading.
    if (this->micro_wake_word_->get_model_by_id(id) != nullptr || this->is_wake_word_pending_(id)) {
      continue;
    }
    const CachedExternalWakeWord *cached = this->find_cached_wake_word_(id);
    if (cached == nullptr) {
      // Not advertised at the moment. Keep the slot: the user has not changed their mind, and Home Assistant
      // may offer the wake word again. claim_runtime_slot_ reuses the slot if something else needs one.
      continue;
    }

    // Only re-download what the user had turned on.
    bool enabled = false;
    if (!this->runtime_slot_enabled_prefs_[slot].load(&enabled) || !enabled) {
      continue;
    }
    ESP_LOGD(TAG, "Restoring runtime model %s", id.c_str());
    this->model_download_queue_.push_back(*cached);
    this->pending_active_wake_words_.push_back(id);
  }

  this->try_start_model_load_task_();
}

CachedExternalWakeWord *VoiceAssistant::find_cached_wake_word_(const std::string &id) {
  for (auto &entry : this->external_wake_words_cache_) {
    if (entry.id == id) {
      return &entry;
    }
  }
  return nullptr;
}

bool VoiceAssistant::is_wake_word_pending_(const std::string &id) const {
  return std::find(this->pending_active_wake_words_.begin(), this->pending_active_wake_words_.end(), id) !=
         this->pending_active_wake_words_.end();
}

void VoiceAssistant::erase_pending_wake_word_(const std::string &id) {
  auto it = std::find(this->pending_active_wake_words_.begin(), this->pending_active_wake_words_.end(), id);
  if (it != this->pending_active_wake_words_.end()) {
    this->pending_active_wake_words_.erase(it);
  }
}

const char *VoiceAssistant::runtime_slot_id_(size_t slot) {
  // The leading underscore keeps these clear of a real wake word id, which Home Assistant takes from the stem
  // of a file in its custom_wake_words directory.
  static constexpr const char *slot_ids[RUNTIME_WAKE_WORD_SLOTS] = {"_ww_slot_0", "_ww_slot_1"};
  return slot_ids[slot];
}

void VoiceAssistant::load_runtime_slots_() {
  this->runtime_wake_word_slots_pref_ =
      global_preferences->make_preference<RuntimeWakeWordSlots>(fnv1_hash("voice_assistant_ww_slots"));
  for (size_t slot = 0; slot < RUNTIME_WAKE_WORD_SLOTS; slot++) {
    this->runtime_slot_enabled_prefs_[slot] = global_preferences->make_preference<bool>(
        micro_wake_word::WakeWordModel::enabled_preference_key(VoiceAssistant::runtime_slot_id_(slot)));
  }
  if (!this->runtime_wake_word_slots_pref_.load(&this->runtime_wake_word_slots_)) {
    this->runtime_wake_word_slots_ = {};
    return;
  }
  // A record written by another build could be missing its terminator; make every slot a safe C string.
  for (auto &id : this->runtime_wake_word_slots_.ids) {
    id[MAX_WAKE_WORD_ID_LENGTH - 1] = '\0';
  }
}

void VoiceAssistant::save_runtime_slots_() {
  this->runtime_wake_word_slots_pref_.save(&this->runtime_wake_word_slots_);
}

size_t VoiceAssistant::find_runtime_slot_(const std::string &id) const {
  for (size_t slot = 0; slot < RUNTIME_WAKE_WORD_SLOTS; slot++) {
    const char *slot_id = this->runtime_wake_word_slots_.ids[slot];
    if (slot_id[0] != '\0' && id == slot_id) {
      return slot;
    }
  }
  return RUNTIME_WAKE_WORD_SLOTS;
}

size_t VoiceAssistant::claim_runtime_slot_(const std::string &id) {
  size_t slot = this->find_runtime_slot_(id);
  if (slot < RUNTIME_WAKE_WORD_SLOTS) {
    this->set_runtime_slot_enabled_(slot, true);
    return slot;  // Already has one.
  }
  for (size_t candidate = 0; candidate < RUNTIME_WAKE_WORD_SLOTS; candidate++) {
    if (this->runtime_wake_word_slots_.ids[candidate][0] == '\0') {
      slot = candidate;
      break;
    }
  }
  if (slot == RUNTIME_WAKE_WORD_SLOTS) {
    // Both taken. Reuse one whose wake word Home Assistant no longer advertises: it can never be downloaded
    // again, so holding the slot for it would lock the user out of choosing something that can.
    for (size_t candidate = 0; candidate < RUNTIME_WAKE_WORD_SLOTS; candidate++) {
      if (this->find_cached_wake_word_(this->runtime_wake_word_slots_.ids[candidate]) == nullptr) {
        slot = candidate;
        break;
      }
    }
  }
  if (slot == RUNTIME_WAKE_WORD_SLOTS) {
    return slot;
  }
  std::strncpy(this->runtime_wake_word_slots_.ids[slot], id.c_str(), MAX_WAKE_WORD_ID_LENGTH - 1);
  this->runtime_wake_word_slots_.ids[slot][MAX_WAKE_WORD_ID_LENGTH - 1] = '\0';
  this->save_runtime_slots_();
  // A slot is only ever claimed because Home Assistant asked for this wake word, so record that it is wanted
  // now rather than when the download lands: a reboot mid-download must still restore the user's choice.
  this->set_runtime_slot_enabled_(slot, true);
  return slot;
}

void VoiceAssistant::set_runtime_slot_enabled_(size_t slot, bool enabled) {
  this->runtime_slot_enabled_prefs_[slot].save(&enabled);
}

void VoiceAssistant::clear_runtime_slot_(size_t slot) {
  if (slot >= RUNTIME_WAKE_WORD_SLOTS || this->runtime_wake_word_slots_.ids[slot][0] == '\0') {
    return;
  }
  this->runtime_wake_word_slots_.ids[slot][0] = '\0';
  this->save_runtime_slots_();
}

void VoiceAssistant::abandon_runtime_model_(const std::string &id) {
  ESP_LOGW(TAG, "Giving up on wake word %s", id.c_str());
  const size_t slot = this->find_runtime_slot_(id);
  if (slot < RUNTIME_WAKE_WORD_SLOTS) {
    // Persist the slot as off before releasing it, so a reboot does not restore a wake word that just failed
    // to load, and Home Assistant's select reads as no wake word rather than one that is not running.
    this->set_runtime_slot_enabled_(slot, false);
    this->clear_runtime_slot_(slot);
  }
  this->erase_pending_wake_word_(id);
  this->enable_fallback_model_();
}

void VoiceAssistant::enable_fallback_model_() {
  for (auto *model : this->micro_wake_word_->get_wake_words()) {
    if (model->is_enabled()) {
      return;  // Something is still listening.
    }
  }
  const std::vector<std::string> runtime_ids = this->micro_wake_word_->get_runtime_model_ids();
  for (auto *model : this->micro_wake_word_->get_wake_words()) {
    // Only a compiled-in model is a dependable fallback: a downloaded one can be unloaded again at any point.
    if (std::find(runtime_ids.begin(), runtime_ids.end(), model->get_id()) != runtime_ids.end()) {
      continue;
    }
    model->enable();
    ESP_LOGW(TAG, "Falling back to wake word %s", model->get_id().c_str());
    return;
  }
  ESP_LOGW(TAG, "No wake word is running: there is no compiled-in model to fall back to");
}

void VoiceAssistant::try_start_model_load_task_() {
  if (this->http_request_ == nullptr || this->micro_wake_word_ == nullptr) {
    return;
  }
  // One task at a time; nothing to do if it is already running or there is no queued work.
  if (this->model_load_task_handle_ != nullptr || this->model_download_queue_.empty()) {
    return;
  }

  // Drop queued entries that are already loaded (a repeated activation raced with an in-flight download).
  auto &queue = this->model_download_queue_;
  queue.erase(std::remove_if(queue.begin(), queue.end(),
                             [this](const CachedExternalWakeWord &ww) {
                               return this->micro_wake_word_->get_model_by_id(ww.id) != nullptr;
                             }),
              queue.end());
  if (queue.empty()) {
    return;
  }

  auto *params = new ModelLoadTaskParams{this, std::move(this->model_download_queue_),
                                         this->micro_wake_word_->get_features_step_size()};
  this->model_download_queue_.clear();  // moved-from vector: make it definitively empty

  BaseType_t result = xTaskCreate(VoiceAssistant::model_load_task, "model_load", MODEL_LOAD_TASK_STACK_SIZE, params, 1,
                                  &this->model_load_task_handle_);

  if (result != pdPASS || this->model_load_task_handle_ == nullptr) {
    ESP_LOGE(TAG, "Failed to create model load task");
    this->model_load_task_handle_ = nullptr;
    // We're on the main loop: do the failure bookkeeping inline for every queued model.
    for (const auto &cached_ww : params->models_to_load) {
      this->abandon_runtime_model_(cached_ww.id);
    }
    delete params;
    return;
  }
}

void VoiceAssistant::model_load_task(void *params) {
  ModelLoadTaskParams *task_params = static_cast<ModelLoadTaskParams *>(params);
  VoiceAssistant *this_va = task_params->voice_assistant;
  const uint8_t features_step_size = task_params->features_step_size;

  ESP_LOGD(TAG, "Model load task started for %zu model(s)", task_params->models_to_load.size());

  for (const auto &cached_ww : task_params->models_to_load) {
    // Copy everything the handoffs need out of cached_ww up front. cached_ww is owned by task_params (freed
    // when this task exits), so no deferred lambda may capture it by reference.
    const std::string id = cached_ww.id;
    ESP_LOGD(TAG, "Processing model: %s", id.c_str());

    // Shared failure step, run on the main loop: release the slot and fall back to a compiled-in wake word.
    auto fail = [this_va, id]() { this_va->defer([this_va, id]() { this_va->abandon_runtime_model_(id); }); };

    // 1. Download the manifest.
    auto manifest_container = this_va->http_request_->get(cached_ww.url);
    if (!manifest_container || manifest_container->status_code != 200) {
      ESP_LOGW(TAG, "Failed to download manifest for %s from %s", id.c_str(), cached_ww.url.c_str());
      if (manifest_container) {
        manifest_container->end();
      }
      fail();
      continue;
    }
    // A chunked response carries no usable content length: ESP-IDF reports 0 and Arduino reports SIZE_MAX.
    // Read up to the cap in that case and rely on get_bytes_read() below for the size that actually arrived.
    const size_t manifest_length = manifest_container->content_length;
    const bool manifest_length_known = manifest_length != 0 && manifest_length != SIZE_MAX;
    if (manifest_length_known && manifest_length > MAX_MANIFEST_SIZE) {
      ESP_LOGW(TAG, "Manifest for %s is larger than %zu bytes", id.c_str(), MAX_MANIFEST_SIZE);
      manifest_container->end();
      fail();
      continue;
    }
    const size_t manifest_size = manifest_length_known ? manifest_length : MAX_MANIFEST_SIZE;
    std::string manifest_str;
    manifest_str.resize(manifest_size);
    auto manifest_read =
        http_read_fully_off_loop(manifest_container.get(), reinterpret_cast<uint8_t *>(manifest_str.data()),
                                 manifest_size, MODEL_DOWNLOAD_CHUNK_SIZE, this_va->http_request_->get_timeout());
    size_t manifest_bytes = manifest_container->get_bytes_read();
    manifest_container->end();
    if (manifest_read.status != http_request::HttpReadStatus::OK || manifest_bytes == 0) {
      ESP_LOGW(TAG, "Failed to read manifest for %s", id.c_str());
      fail();
      continue;
    }
    manifest_str.resize(manifest_bytes);  // trim to what actually arrived

    // 2. Parse the manifest.
    std::string model_url;
    std::string wake_word;
    float probability_cutoff = 0.0f;
    uint32_t sliding_window_size = 0;
    uint32_t tensor_arena_size = 0;
    int manifest_feature_step_size = -1;
    bool parse_success = json::parse_json(manifest_str, [&](JsonObject root) -> bool {
      if (!root["model"].is<const char *>() || !root["wake_word"].is<const char *>() ||
          !root["micro"].is<JsonObject>()) {
        ESP_LOGE(TAG, "Manifest does not contain required fields");
        return false;
      }
      model_url = root["model"].as<std::string>();
      wake_word = root["wake_word"].as<std::string>();

      JsonObject micro = root["micro"];
      if (!micro["probability_cutoff"].is<float>() || !micro["sliding_window_size"].is<uint32_t>() ||
          !micro["tensor_arena_size"].is<uint32_t>() || !micro["feature_step_size"].is<int>()) {
        ESP_LOGE(TAG, "Manifest micro section does not contain required fields");
        return false;
      }
      probability_cutoff = micro["probability_cutoff"];
      sliding_window_size = micro["sliding_window_size"];
      tensor_arena_size = micro["tensor_arena_size"];
      manifest_feature_step_size = micro["feature_step_size"];
      return true;
    });
    if (!parse_success) {
      ESP_LOGW(TAG, "Failed to parse manifest JSON for %s", id.c_str());
      fail();
      continue;
    }

    // A model trained with a different feature step size would silently produce garbage inferences.
    if (manifest_feature_step_size != static_cast<int>(features_step_size)) {
      ESP_LOGE(TAG, "Model %s feature step size %d does not match device's %u; rejecting", id.c_str(),
               manifest_feature_step_size, features_step_size);
      fail();
      continue;
    }

    // Validate model hyper-parameters for sanity: a probability cutoff outside [0, 1] overflows the
    // uint8_t quantization, a zero sliding window divides by zero when averaging, and an
    // out-of-range arena could fail to allocate memory.
    if (probability_cutoff < 0.0f || probability_cutoff > 1.0f || sliding_window_size == 0 ||
        sliding_window_size > MAX_SLIDING_WINDOW_SIZE || tensor_arena_size == 0 ||
        tensor_arena_size > MAX_TENSOR_ARENA_SIZE) {
      ESP_LOGE(TAG, "Model %s has out-of-range parameters (cutoff %.3f, window %" PRIu32 ", arena %" PRIu32 ")",
               id.c_str(), probability_cutoff, sliding_window_size, tensor_arena_size);
      fail();
      continue;
    }

    // 3. Resolve a relative "model" filename against the manifest URL; absolute URLs are used as-is.
    if (!model_url.starts_with("http://") && !model_url.starts_with("https://")) {
      size_t slash_pos = cached_ww.url.find_last_of('/');
      if (slash_pos != std::string::npos) {
        // Prepend in place: building the prefix separately would allocate two temporary strings.
        model_url.insert(0, cached_ww.url, 0, slash_pos + 1);
      }
    }
    ESP_LOGD(TAG, "Resolved model URL for %s: %s", id.c_str(), model_url.c_str());

    // 4. Download the model.
    auto container = this_va->http_request_->get(model_url);
    if (!container || container->status_code != 200) {
      ESP_LOGW(TAG, "Failed to connect to model URL for %s", id.c_str());
      if (container) {
        container->end();
      }
      fail();
      continue;
    }
    // Bound the read by the size Home Assistant advertised. A chunked response carries no usable content
    // length (0 on ESP-IDF, SIZE_MAX on Arduino), so it cannot size the buffer on its own.
    const size_t content_length = container->content_length;
    const bool content_length_known = content_length != 0 && content_length != SIZE_MAX;
    size_t model_size = cached_ww.model_size;
    if (model_size == 0) {
      // Home Assistant advertised no size, so the content length is all we have to go on.
      model_size = content_length_known ? content_length : 0;
    } else if (content_length_known && content_length != model_size) {
      ESP_LOGW(TAG, "Model %s content length %zu disagrees with the advertised %" PRIu32 " (SHA256 is authoritative)",
               id.c_str(), content_length, cached_ww.model_size);
    }
    if (model_size == 0) {
      ESP_LOGW(TAG, "Model %s has no known size", id.c_str());
      container->end();
      fail();
      continue;
    }
    auto model_data = std::make_shared<micro_wake_word::ModelData>();
    if (!model_data->allocate(model_size)) {
      ESP_LOGW(TAG, "Failed to allocate %zu bytes for model %s", model_size, id.c_str());
      container->end();
      fail();
      continue;
    }
    auto model_read = http_read_fully_off_loop(container.get(), model_data->get_write_pointer(), model_size,
                                               MODEL_DOWNLOAD_CHUNK_SIZE, this_va->http_request_->get_timeout());
    size_t model_bytes = container->get_bytes_read();
    container->end();
    if (model_read.status != http_request::HttpReadStatus::OK || model_bytes != model_size) {
      ESP_LOGW(TAG, "Failed to read model %s (%zu of %zu bytes)", id.c_str(), model_bytes, model_size);
      fail();
      continue;
    }

    // 5. Verify the SHA256 (static helper: never touches VA state, keeps the hasher in one stack frame).
    if (!verify_model_sha256(model_data->get_write_pointer(), model_size, cached_ww.model_hash)) {
      ESP_LOGW(TAG, "SHA256 validation failed for model %s", id.c_str());
      fail();
      continue;
    }

    // 6. Validate the TFLite header.
    if (!model_data->validate_and_mark_ready()) {
      ESP_LOGW(TAG, "TFLite validation failed for model %s", id.c_str());
      fail();
      continue;
    }

    // 7. Hand off to the main loop. Every capture is by value (strings, POD, the shared_ptr).
    ESP_LOGI(TAG, "Loaded model %s (%zu bytes); handing off to micro_wake_word", id.c_str(), model_size);
    const std::string wake_word_copy = wake_word;
    const std::vector<std::string> trained_languages = cached_ww.trained_languages;
    const uint8_t quantized_cutoff = static_cast<uint8_t>(probability_cutoff * 255);
    const size_t window = sliding_window_size;
    const size_t arena = tensor_arena_size;
    this_va->defer([this_va, id, wake_word_copy, trained_languages, model_data, quantized_cutoff, window, arena]() {
      // The world may have changed while the download was in flight; re-check against current main-loop state.
      if (this_va->find_cached_wake_word_(id) == nullptr) {
        // HA stopped advertising this wake word: discard the download. The model buffer is freed when the
        // last shared_ptr reference (this lambda's capture) drops.
        ESP_LOGW(TAG, "Discarding downloaded model %s: no longer advertised", id.c_str());
        this_va->erase_pending_wake_word_(id);
        return;
      }
      if (this_va->micro_wake_word_->get_model_by_id(id) != nullptr) {
        // A duplicate download slipped through (an earlier pass already added the model, e.g. a config
        // change re-queued it while it was in flight). Benign: leave the existing model enabled. Check
        // before building the model, because a WakeWordModel claims a preference backend that is never
        // freed, so a model built only to be rejected costs internal RAM permanently.
        ESP_LOGD(TAG, "Discarding downloaded model %s: already loaded", id.c_str());
        this_va->erase_pending_wake_word_(id);
        return;
      }

      // A set_configuration while the download was in flight may have withdrawn the activation request.
      const bool still_wanted = this_va->is_wake_word_pending_(id);

      const size_t slot = this_va->find_runtime_slot_(id);
      if (slot >= RUNTIME_WAKE_WORD_SLOTS) {
        // The slot was released while the download was in flight, so there is nowhere to record the model's
        // enabled state. Discard rather than loading a model whose state cannot survive a reboot.
        ESP_LOGW(TAG, "Discarding downloaded model %s: its slot was released", id.c_str());
        this_va->erase_pending_wake_word_(id);
        return;
      }

      auto model = make_unique<micro_wake_word::WakeWordModel>(
          id, model_data, quantized_cutoff, window, wake_word_copy, trained_languages, arena,
          micro_wake_word::WakeWordModel::enabled_preference_key(VoiceAssistant::runtime_slot_id_(slot)));
      auto *raw = model.get();
      if (!this_va->micro_wake_word_->add_runtime_model(std::move(model))) {
        // The id was free a moment ago and this is the main loop, so a duplicate is no longer possible. What
        // is left is the inference task missing its 500 ms pause handshake.
        this_va->abandon_runtime_model_(id);
        return;
      }
      if (still_wanted) {
        raw->enable();  // persists pref = true via the unified path
        ESP_LOGI(TAG, "Enabled runtime model %s", id.c_str());
      } else {
        // Deactivated while downloading: keep the model loaded for instant re-enable, but leave it off.
        raw->disable();  // persists pref = false
        ESP_LOGI(TAG, "Loaded runtime model %s (left disabled: activation was withdrawn)", id.c_str());
      }
      this_va->erase_pending_wake_word_(id);
    });
  }

  ESP_LOGD(TAG, "Model load task completed");

  // Drain anything queued while the task was busy, then let the next request start a fresh task. Deleting
  // task_params before these deferred lambdas run is safe because every capture above is by value.
  this_va->defer([this_va]() {
    this_va->model_load_task_handle_ = nullptr;
    this_va->try_start_model_load_task_();
  });

  delete task_params;
  vTaskDelete(nullptr);
}
#endif  // USE_MICRO_WAKE_WORD && USE_VOICE_ASSISTANT_RUNTIME_MODEL

VoiceAssistant *global_voice_assistant = nullptr;  // NOLINT(cppcoreguidelines-avoid-non-const-global-variables)

}  // namespace esphome::voice_assistant

#endif  // USE_VOICE_ASSISTANT
