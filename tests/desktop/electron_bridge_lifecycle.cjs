const assert = require("node:assert/strict");
const { once } = require("node:events");
const path = require("node:path");
const { spawnSync } = require("node:child_process");
const { Worker, isMainThread, parentPort, workerData } = require("node:worker_threads");
const addon = path.resolve(process.argv[2]);
const wire = method => JSON.stringify({ version: 1, method, params: {} });

async function terminateWithPending(method) {
  const worker = new Worker(__filename, { argv: [addon], workerData: method });
  await once(worker, "message");
  assert.equal(await worker.terminate(), 1);
}

async function main() {
  const failed = spawnSync(process.execPath, [__filename, addon, "init-failure"], {
    env: { ...process.env, ASTERION_TEST_BRIDGE_INIT_FAILURE: "1" },
    encoding: "utf8",
  });
  if (failed.error) throw failed.error;
  assert.equal(failed.status, 0, failed.stderr || failed.signal);

  // This Worker is the only owner. Its native requests finish only when the runtime stops.
  await terminateWithPending("fixture.untilStop");
  const bridge = require(addon);
  const request = method => bridge.request(wire(method));
  const pending = Array.from({ length: 16 }, () => request("fixture.slow"));
  let running = 0;
  for (let attempt = 0; attempt < 100 && running !== 16; attempt++) {
    running = JSON.parse(await request("runtime.snapshot")).running;
    if (running !== 16) await new Promise(resolve => setTimeout(resolve, 1));
  }
  assert.equal(
    running,
    16,
    "status lane did not respond while all admitted requests were suspended",
  );
  assert.throws(() => request("fixture.slow"), /Too many pending/);
  const emergency = ["getEmergency", "emergencyControl"].map(method =>
    bridge.request(
      JSON.stringify({ method: "trading.call", params: { request: { [method]: {} } } }),
    ),
  );
  await Promise.all([...pending, ...emergency]);
  assert.equal(JSON.parse(await request("runtime.snapshot")).running, 0);
  await assert.rejects(
    request("fixture.fail"),
    error => error.code === "resource_exhausted" && error.message === "Fixture response failure",
  );
  assert.equal(JSON.parse(await request("runtime.snapshot")).running, 0);

  for (let attempt = 0; attempt < 3; attempt++) await terminateWithPending("fixture.slow");
  await Promise.all(Array.from({ length: 16 }, () => request("fixture.slow")));
  assert.deepEqual(
    await Promise.all(Array.from({ length: 8 }, () => bridge.marketWatch(false))),
    Array(8).fill(null),
  );
  bridge.shutdown();
  for (const submit of [() => request("runtime.snapshot"), () => bridge.marketWatch(false)])
    assert.throws(submit, error => error.code === "resource_exhausted");
  console.log("Node-API lifecycle: slow request saturation, failure and forced teardown passed");
}

if (!isMainThread) {
  const bridge = require(addon);
  for (let i = 0; i < 16; i++) bridge.request(wire(workerData));
  for (let i = 0; i < 8; i++) bridge.marketWatch(false);
  parentPort.postMessage("queued");
  // Keep completed watch callbacks queued while native requests are still running.
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0);
} else if (process.argv[3] === "init-failure") {
  assert.throws(
    () => require(addon),
    error =>
      error.code === "recovery_required" &&
      error.message === "Fixture initialization requires recovery",
  );
} else {
  // A lost native completion can let Node exit with main() still pending.
  process.exitCode = 1;
  main().then(
    () => {
      process.exitCode = 0;
    },
    error => console.error(error),
  );
}
