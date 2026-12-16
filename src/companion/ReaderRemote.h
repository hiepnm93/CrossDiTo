#pragma once

// Bluetooth page turner. While a book is open and the "Bluetooth Page Turn"
// setting is on, the companion BLE service advertises so a phone or PC can
// send REMOTE_CONTROL frames (docs/companion-protocol.md). Readers consume the
// queued turns through CompanionState, like tilt events.
namespace companion {

// Call once per main-loop frame. Starts the BLE service when enabled and a
// reader is open, and stops it again when the reader closes or the setting is
// turned off. Only a service this helper started is stopped here, so the
// Phone Companion screen keeps its own start/stop lifecycle. Queued turns are
// dropped outside the reader and while quick-locked.
void updateReaderRemote(bool enabled, bool inReader, bool locked);

}  // namespace companion
