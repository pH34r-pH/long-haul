// The synthetic F0 toy workload (contract toy-f0-contract-v1): one thread, no model, no GPU, no sensors.
// The gateway recomputes this itself; the result is evidence only if it matches. Not a benchmark.
export function solveToyJob(input) {
  if (!Array.isArray(input) || input.length > 10000 || !input.every((n) => Number.isSafeInteger(n) && n >= 0 && n < 1000)) {
    throw new TypeError("Unexpected toy job input");
  }
  let sum = 0;
  for (const value of input) sum += value;
  return { count: input.length, sum };
}
