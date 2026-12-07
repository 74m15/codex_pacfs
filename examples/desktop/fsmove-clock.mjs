const emptyTiming = () => ({scan: 0, copy: 0, uncertain: 0});
const maxSilence = 5000;
const maxClockDrift = 2000;

export class MoveClock {
  constructor({now = () => performance.now(), wall = () => Date.now()} = {}) {
    this.now = now;
    this.wall = wall;
    this.timing = emptyTiming();
    this.phase = null;
  }

  sample(boundary) {
    const current = {monotonic: this.now(), wall: this.wall()};
    const previous = this.previous;
    this.previous = current;
    if (!this.phase || !previous) return;

    const elapsed = current.monotonic - previous.monotonic;
    const wallElapsed = current.wall - previous.wall;
    // A thawed page can deliver a lifecycle event after the interval it describes.
    const delayedBoundary = boundary != null && previous.wall <= boundary && current.wall - boundary > maxClockDrift;
    if (elapsed < 0 || elapsed > maxSilence || Math.abs(elapsed - wallElapsed) > maxClockDrift || delayedBoundary) {
      this.timing.uncertain++;
    } else {
      this.timing[this.phase] += elapsed;
    }
  }

  restore(saved, carry = false) {
    this.sample();
    const timing = {...emptyTiming(), ...saved};
    for (const phase of Object.keys(emptyTiming())) {
      this.timing[phase] = timing[phase] + (carry ? this.timing[phase] : 0);
    }
  }

  start(phase) {
    this.sample();
    this.phase = phase;
  }

  stop() {
    this.sample();
    this.phase = null;
  }

  elapsed() {
    this.sample();
    return {...this.timing};
  }
}
