#pragma once

// Bluetooth page turner. While a book is open and the "Bluetooth Page Turn"
// setting is on, the companion BLE service advertises so a phone or PC can
// send REMOTE_CONTROL frames (docs/companion-protocol.md). Readers consume the
// queued turns through CompanionState, like tilt events.
namespace companion {

// Call once per main-loop frame. Starts the BLE service when enabled and a
// reader is open, and stops it again when the setting is turned off, or when
// no reader is open and nothing is connected. While a phone or PC stays
// connected the link survives the trip from the library into a book. Only a
// service this helper owns is stopped here, so the Phone Companion screen
// keeps its own start/stop lifecycle. Queued turns are dropped outside the
// reader and while quick-locked.
void updateReaderRemote(bool enabled, bool inReader, bool locked);

// Called by the Phone Companion screen on exit instead of stopping the
// service, when the page turner is on and a device is connected: hands the
// running service to updateReaderRemote() so the connection is kept.
void adoptServiceForReader();

// Low-memory chapter layout. The NimBLE host and controller keep tens of KB of
// internal heap while the page turner runs, which is enough to push a large
// chapter under the EPUB layout floor. The reader may pause the page turner,
// retry the layout, then resume it. Both calls are safe from any task.
//
// pauseReaderRemoteForMemory() stops the BLE service only when the page
// turner owns it, and returns true when it did. While paused,
// updateReaderRemote() does not restart it. resumeReaderRemoteAfterMemory()
// lets updateReaderRemote() bring it back after a short settle delay, so the
// page that was just laid out can render before NimBLE takes its heap back.
// The phone or PC then reconnects as after any BLE drop. The user's setting
// is never changed.
bool pauseReaderRemoteForMemory(const char* reason);
void resumeReaderRemoteAfterMemory();

// Pauses the page turner for one scope (a single reader render) and resumes
// it on every return path.
class ScopedReaderRemoteMemoryPause {
 public:
  ScopedReaderRemoteMemoryPause() = default;
  ScopedReaderRemoteMemoryPause(const ScopedReaderRemoteMemoryPause&) = delete;
  ScopedReaderRemoteMemoryPause& operator=(const ScopedReaderRemoteMemoryPause&) = delete;
  ~ScopedReaderRemoteMemoryPause() {
    if (paused_) resumeReaderRemoteAfterMemory();
  }

  // Returns true only when this call paused the radio, so callers retry a
  // failed layout once per freed radio and never with nothing freed.
  bool pause(const char* reason) {
    if (paused_) return false;
    paused_ = pauseReaderRemoteForMemory(reason);
    return paused_;
  }
  bool active() const { return paused_; }

 private:
  bool paused_ = false;
};

}  // namespace companion
