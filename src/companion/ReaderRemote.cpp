#include "ReaderRemote.h"

#include <Logging.h>

#include "CompanionService.h"
#include "CompanionState.h"

namespace companion {

namespace {
// True only while the service is running because of this helper.
bool startedForReader = false;
// After a failed start, wait for the reader to close before trying again so a
// broken radio does not retry NimBLE init on every frame.
bool startFailedForReader = false;
}  // namespace

void updateReaderRemote(bool enabled, bool inReader, bool locked) {
  CompanionState& state = CompanionState::getInstance();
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
