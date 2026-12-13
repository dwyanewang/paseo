import { rmSync } from "node:fs";
import { test as vitest } from "vitest";

export function fixtureTests(createFixture) {
  function withFixture(options, callback) {
    const fixture = createFixture(options);
    try {
      return callback(fixture);
    } finally {
      rmSync(fixture.fixtureRoot || fixture.root, { recursive: true, force: true });
    }
  }
  function test(title, callback, options = {}, timeout) {
    const duration = typeof options === "number" ? options : timeout;
    const testOptions = { timeout: duration };
    if (callback.length === 0) return vitest(title, testOptions, callback);
    const fixtureOptions = typeof options === "number" ? {} : options;
    return vitest(title, testOptions, () => withFixture(fixtureOptions, callback));
  }
  test.fixture = withFixture;
  test.each = vitest.each.bind(vitest);
  test.with = (options) => (title, callback, timeout) =>
    vitest(title, { timeout }, () => withFixture(options, callback));
  return test;
}
