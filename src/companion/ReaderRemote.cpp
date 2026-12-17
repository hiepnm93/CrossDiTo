#include "ReaderRemote.h"

#include <Arduino.h>
#include <Logging.h>

#include <mutex>

#include "CompanionService.h"
#include "CompanionState.h"

namespace companion {

namespace {
// True only while the service is running because of this helper.
bool startedForReader = false;
// After a failed start, wait for the reader to close before trying again so a
// broken radio does not retry NimBLE init on every frame.
bool startFailedForReader = false;

// Low-memory layout pause. The reader render task pauses and resumes; the
// main loop starts and stops the service. The mutex keeps NimBLE init/deinit
// from running on both tasks at once.
std::mutex remoteMutex;
bool pausedForMemory = false;
unsigned long pausedAtMs = 0;
unsigned long resumeAfterMs = 0;
bool resumePending = false;
// Wait this long after the layout finished before NimBLE takes its heap back,
// so the reader can render the page it just laid out.
constexpr unsigned long RESUME_SETTLE_MS = 2000;
// A pause that is never resumed (a render path that returned in an unexpected
// way) must not leave the page turner off for the rest of the session.
constexpr unsigned long PAUSE_MAX_MS = 120000;
}  // namespace

bool pauseReaderRemoteForMemory(const char* reason) {
  std::lock_guard<std::mutex> lock(remoteMutex);
  if (!startedForReader || !CompanionService::isRunning()) return false;
  CompanionService::stop();
  startedForReader = false;
  pausedForMemory = true;
  resumePending = false;
  pausedAtMs = millis();
  LOG_INF("COMPANION", "Bluetooth page turner paused for low memory (%s); free=%u maxAlloc=%u", reason ? reason : "",
          ESP.getFreeHeap(), ESP.getMaxAllocHeap());
  return true;
}

void resumeReaderRemoteAfterMemory() {
  std::lock_guard<std::mutex> lock(remoteMutex);
  if (!pausedForMemory) return;
  resumePending = true;
  resumeAfterMs = millis() + RESUME_SETTLE_MS;
}

void updateReaderRemote(bool enabled, bool inReader, bool locked) {
  std::lock_guard<std::mutex> lock(remoteMutex);
  CompanionState& state = CompanionState::getInstance();

  if (pausedForMemory) {
    const unsigned long now = millis();
    const bool settled = resumePending && static_cast<long>(now - resumeAfterMs) >= 0;
    const bool expired = now - pausedAtMs >= PAUSE_MAX_MS;
    if (!inReader || settled || expired) {
      pausedForMemory = false;
      resumePending = false;
      if (inReader && enabled) LOG_INF("COMPANION", "Bluetooth page turner resuming after low-memory pause");
    } else {
      if (locked) state.clearRemoteCommands();
      return;
    }
  }
  const bool wanted = enabled && inReader;
  // Keep an owned service while a device is connected, so moving between the
  // library and a book does not drop the phone or PC.
  const bool keep = enabled && (inReader || state.isConnected());

  if (startedForReader && !CompanionService::isRunning()) {
    // Someone else stopped the service; forget ownership.
    startedForReader = false;
  }

  if (wanted && !CompanionService::isRunning() && !startFailedForReader) {
    if (CompanionService::start()) {
      startedForReader = true;
      LOG_INF("COMPANION", "Bluetooth page turner on");
    } else {
      startFailedForReader = true;
      LOG_ERR("COMPANION", "Bluetooth page turner could not start BLE");
    }
  } else if (!keep && startedForReader) {
    CompanionService::stop();
    startedForReader = false;
    LOG_INF("COMPANION", "Bluetooth page turner off");
  }

  if (!inReader) {
    startFailedForReader = false;
  }
  if (!inReader || locked) {
    state.clearRemoteCommands();
  }
}

void adoptServiceForReader() {
  if (CompanionService::isRunning()) {
    startedForReader = true;
    LOG_INF("COMPANION", "Bluetooth page turner kept the connection");
  }
}

}  // namespace companion
