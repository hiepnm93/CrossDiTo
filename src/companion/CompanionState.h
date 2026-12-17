#pragma once

#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>

#include <atomic>
#include <cstdint>

#include "CompanionProtocol.h"

// Shared state between the BLE service (NimBLE host task) and the companion
// activity (main loop task). Fixed-size storage only; the weather snapshot is
// copied under the mutex so neither side ever touches the other's buffers.
namespace companion {

class CompanionState {
 public:
  static CompanionState& getInstance() {
    static CompanionState instance;
    return instance;
  }

  // Monotonic change counter; the activity polls it in loop() and re-renders
  // only when it moved, so BLE traffic never causes extra e-ink refreshes.
  uint32_t revision() const { return revision_.load(); }

  void setConnected(bool connected) {
    if (mutex_ == nullptr) return;
    if (xSemaphoreTake(mutex_, portMAX_DELAY) == pdTRUE) {
      if (connected_ != connected) {
        connected_ = connected;
        revision_.fetch_add(1);
      }
      xSemaphoreGive(mutex_);
    }
  }

  bool isConnected() const {
    if (mutex_ == nullptr) return false;
    bool connected = false;
    if (xSemaphoreTake(mutex_, 0) == pdTRUE) {
      connected = connected_;
      xSemaphoreGive(mutex_);
    }
    return connected;
  }

  void setWeather(const WeatherData& weather) {
    if (mutex_ == nullptr) return;
    if (xSemaphoreTake(mutex_, portMAX_DELAY) == pdTRUE) {
      weather_ = weather;
      hasWeather_ = true;
      revision_.fetch_add(1);
      xSemaphoreGive(mutex_);
    }
  }

  // Copies the latest weather into out. Returns false when nothing was
  // received yet in this session.
  bool getWeather(WeatherData& out) const {
    if (mutex_ == nullptr) return false;
    bool ok = false;
    if (xSemaphoreTake(mutex_, 0) == pdTRUE) {
      if (hasWeather_) {
        out = weather_;
        ok = true;
      }
      xSemaphoreGive(mutex_);
    }
    return ok;
  }

  void setLastError(ParseError error) {
    if (mutex_ == nullptr) return;
    if (xSemaphoreTake(mutex_, portMAX_DELAY) == pdTRUE) {
      if (lastError_ != error) {
        lastError_ = error;
        revision_.fetch_add(1);
      }
      xSemaphoreGive(mutex_);
    }
  }

  // Remote page turns. The BLE task queues them; the reader consumes them on
  // its next loop, like tilt events. The queue is a signed net count (positive
  // = forward) capped at REMOTE_QUEUE_MAX, so a burst of taps while a page is
  // rendering never turns more than a few pages, and prev + next cancel out.
  static constexpr int REMOTE_QUEUE_MAX = 3;

  void queueRemoteCommand(RemoteCommand command) {
    const int step = command == RemoteCommand::NEXT_PAGE ? 1 : -1;
    int current = remotePending_.load();
    int next = 0;
    do {
      next = current + step;
      if (next > REMOTE_QUEUE_MAX) next = REMOTE_QUEUE_MAX;
      if (next < -REMOTE_QUEUE_MAX) next = -REMOTE_QUEUE_MAX;
    } while (!remotePending_.compare_exchange_weak(current, next));
    remoteActivity_.store(true);
  }

  // Consumes one queued forward turn. Returns false when none is pending.
  bool takeRemoteNext() { return takeRemote(1); }
  // Consumes one queued backward turn. Returns false when none is pending.
  bool takeRemotePrev() { return takeRemote(-1); }

  // True while at least one queued turn is waiting. Non-consuming, so long
  // background work can yield to a pending remote page turn.
  bool hasRemoteCommand() const { return remotePending_.load() != 0; }

  // Drops queued turns (outside the reader, or while quick-locked), so taps
  // sent on another screen never flip pages later.
  void clearRemoteCommands() { remotePending_.store(0); }

  // Non-consuming for the queue: true once after any remote command arrived,
  // so the main loop can reset the auto-sleep timer.
  bool takeRemoteActivity() { return remoteActivity_.exchange(false); }

  ParseError getLastError() const {
    if (mutex_ == nullptr) return ParseError::NONE;
    ParseError error = ParseError::NONE;
    if (xSemaphoreTake(mutex_, 0) == pdTRUE) {
      error = lastError_;
      xSemaphoreGive(mutex_);
    }
    return error;
  }

 private:
  CompanionState() : mutex_(xSemaphoreCreateMutex()) {}
  // Static singleton; never destroyed.
  ~CompanionState() = default;

  bool takeRemote(int direction) {
    int current = remotePending_.load();
    while (direction > 0 ? current > 0 : current < 0) {
      if (remotePending_.compare_exchange_weak(current, current - direction)) {
        return true;
      }
    }
    return false;
  }

  SemaphoreHandle_t mutex_ = nullptr;
  std::atomic<uint32_t> revision_{0};
  std::atomic<int> remotePending_{0};
  std::atomic<bool> remoteActivity_{false};
  bool connected_ = false;
  bool hasWeather_ = false;
  ParseError lastError_ = ParseError::NONE;
  WeatherData weather_{};
};

}  // namespace companion
