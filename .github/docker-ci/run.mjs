import { randomUUID } from 'node:crypto';
import { Sandboxes, pat } from '@docker/sandboxes';

const { DOCKER_ID, DOCKER_PAT, NOOK_TEST_SHA, NOOK_SANDBOX_NAME } = process.env;
if (!DOCKER_ID || !DOCKER_PAT) {
  throw new Error('Set DOCKER_ID and DOCKER_PAT in the docker-cloud environment.');
}
if (!/^[a-f0-9]{40}$/.test(NOOK_TEST_SHA ?? '')) {
  throw new Error('NOOK_TEST_SHA must be a full Git commit SHA.');
}

const displayName = NOOK_SANDBOX_NAME || `nook-ci-${randomUUID()}`;
const client = new Sandboxes({
  auth: pat({ username: DOCKER_ID, personalAccessToken: DOCKER_PAT }),
});

let sandbox;
try {
  sandbox = await client.create({
    displayName,
    imageRef: 'docker.io/library/python:3.12-bookworm',
    resources: 'small',
    lifecycle: { timeoutMs: 3_600_000, onTimeout: 'delete' },
  }, { idempotencyKey: displayName, timeoutMs: 60_000 });
  console.log(`Created ${sandbox.name} for ${NOOK_TEST_SHA}`);

  sandbox = await sandbox.waitUntilRunning({ timeoutMs: 300_000 });
  const result = await sandbox.processes.run({
    args: ['bash', '-euc', [
      'workdir=$(mktemp -d)',
      'git -C "$workdir" init --quiet',
      'git -C "$workdir" fetch --quiet --depth=1 https://github.com/Sppqq/nook.git "$1"',
      'git -C "$workdir" checkout --quiet --detach FETCH_HEAD',
      'cd "$workdir"',
      'python --version',
      'export MPLBACKEND=Agg',
      'python -m pip install --disable-pip-version-check -r requirements.txt',
      'python -m unittest discover -s tests -v',
      'python setup/nook-api/test_api.py',
      'python -m tools.smoke_runtime',
    ].join('\n'), 'nook-ci', NOOK_TEST_SHA],
  }, { timeoutMs: 900_000 });

  // Sandbox output is test data. Do not interpret it as GitHub workflow commands.
  const resumeCommands = randomUUID();
  if (process.env.GITHUB_ACTIONS) console.log(`::stop-commands::${resumeCommands}`);
  console.log(result.stdout);
  console.error(result.stderr);
  if (process.env.GITHUB_ACTIONS) console.log(`::${resumeCommands}::`);
  if (result.exitCode !== 0) throw new Error(`Nook tests exited with code ${result.exitCode}.`);
} finally {
  try {
    if (sandbox) {
      const current = await sandbox.refresh();
      const deleting = await current.delete({ force: true });
      await deleting?.waitUntilDeleted({ timeoutMs: 120_000 });
      console.log(`Deleted ${sandbox.name}`);
    }
  } finally {
    await client.close();
  }
}
