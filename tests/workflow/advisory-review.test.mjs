import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { join } from 'node:path';
import { test } from 'node:test';

import { data, Evaluator, Lexer, Parser } from '@actions/expressions';
import { parse } from 'yaml';

const workflow = parse(readFileSync(
  new URL('../../.github/workflows/advisory-review.yml', import.meta.url),
  'utf8',
));
const { preflight, review } = workflow.jobs;
const repository = 'okrahman/hobby-developer-review-skill';
const maintainer = 'okrahman';
const bot = 'openbotgit[bot]';
const outsider = 'external-user';

function evaluate(source, context) {
  // The standalone expression library lacks Actions job status functions.
  const expression = source.replaceAll('cancelled()', 'false').replace(/^\$\{\{([\s\S]*)\}\}$/, '$1').trim();
  const { tokens } = new Lexer(expression).lex();
  const parsed = new Parser(tokens, Object.keys(context), []).parse();
  const values = JSON.parse(JSON.stringify(context), data.reviver);
  return new Evaluator(parsed, values).evaluate().coerceString();
}

function githubContext({
  action = 'opened',
  repo = repository,
  headRepo = repo,
  baseRepo = repo,
  baseRef = 'main',
  state = 'open',
  headSha = 'a'.repeat(40),
  runId = '501',
  runAttempt = '1',
  draft = false,
  author = maintainer,
  actor = maintainer,
  triggeringActor = actor,
} = {}) {
  return {
    repository: repo,
    run_attempt: runAttempt,
    run_id: runId,
    actor,
    triggering_actor: triggeringActor,
    event: {
      action,
      pull_request: {
        number: 7,
        draft,
        state,
        base: { ref: baseRef, repo: { full_name: baseRepo } },
        head: { sha: headSha, repo: { full_name: headRepo } },
        user: { login: author },
      },
    },
  };
}

function runPreflight(secrets, {
  response = JSON.stringify(githubContext({ draft: true }).event.pull_request),
  apiStatus = 0,
} = {}) {
  const directory = mkdtempSync(join(tmpdir(), 'advisory-preflight-'));
  try {
    const output = join(directory, 'output');
    const summary = join(directory, 'summary');
    writeFileSync(output, '');
    writeFileSync(summary, '');
    const step = preflight.steps.find(({ id }) => id === 'keys');
    const flags = Object.fromEntries(
      Object.entries(step.env).map(([key, source]) => [key, evaluate(source, { secrets, github: { token: 'fixture-token', ...githubContext({ draft: true }) } })]),
    );

    const bin = join(directory, 'bin');
    const ghStub = join(bin, 'gh');
    mkdirSync(bin, { recursive: true });
    writeFileSync(ghStub, [
      '#!/bin/sh',
      "printf '%s\\n' \"$FIXTURE_RESPONSE\"",
      "printf '%s\\n' 'fixture API detail' >&2",
      'exit "$FIXTURE_STATUS"',
    ].join('\n'), { mode: 0o755 });
    const result = spawnSync('bash', ['--noprofile', '--norc', '-e', '-c', step.run], {
      encoding: 'utf8',
      env: {
        PATH: `${bin}:${process.env.PATH}`,
        GITHUB_REPOSITORY: repository,
        ...flags,
        GITHUB_OUTPUT: output,
        GITHUB_STEP_SUMMARY: summary,
        FIXTURE_RESPONSE: response,
        FIXTURE_STATUS: String(apiStatus),
      },
    });
    assert.equal(result.error, undefined);

    const stepOutputs = Object.fromEntries(
      readFileSync(output, 'utf8').split('\n').filter(Boolean).map(line => line.split('=')),
    );
    const outputs = Object.fromEntries(
      Object.entries(preflight.outputs).map(([key, source]) => [
        key, evaluate(source, { steps: { keys: { outputs: stepOutputs } }, github: githubContext({ draft: true }) }),
      ]),
    );
    return { stepOutputs, outputs, summary: readFileSync(summary, 'utf8'), result };
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
}

test('eligible draft events admit both trusted accounts', () => {
  for (const action of ['opened', 'reopened', 'synchronize', 'converted_to_draft']) {
    for (const actor of [maintainer, bot]) {
      const github = githubContext({ action, author: actor, actor, draft: true });
      assert.equal(evaluate(preflight.if, { github }), 'true', [action, actor].join(' '));
      assert.equal(groupKey(workflow.concurrency.group, github), `advisory-pr-7-${'a'.repeat(40)}`);
      assert.equal(groupKey(workflow.concurrency.group, {...github, run_attempt: '2'}),
        'advisory-run-501-2');
    }
  }
});

test('preflight rejects non-drafts, forks and untrusted actors independently', () => {
  const scenarios = {
    'non-draft opened': { draft: false },
    ready: { action: 'ready_for_review', draft: true },
    closed: { action: 'closed', state: 'closed', draft: true },
    fork: { draft: true, headRepo: 'another-owner/hobby-developer-review-skill' },
    'fork base': { draft: true, baseRepo: 'another-owner/hobby-developer-review-skill' },
    'wrong base ref': { draft: true, baseRef: 'develop' },
    'other repository': { draft: true, repo: 'another-owner/hobby-developer-review-skill', headRepo: 'another-owner/hobby-developer-review-skill', baseRepo: 'another-owner/hobby-developer-review-skill' },
    'untrusted author': { draft: true, author: outsider },
    'untrusted original actor': { draft: true, actor: outsider, triggeringActor: maintainer },
    'untrusted rerun actor': { draft: true, triggeringActor: outsider },
    'rerun attempt 2': { draft: true, runAttempt: '2' },
    'closed draft synchronize': { draft: true, state: 'closed', action: 'synchronize' },
  };
  for (const [name, options] of Object.entries(scenarios)) {
    const github = githubContext({ action: 'opened', ...options });
    assert.equal(evaluate(preflight.if, { github }), 'false', name);
    assert.equal(groupKey(workflow.concurrency.group, github),
      `advisory-run-501-${github.run_attempt}`, name);
  }
});

test('late ready and close events cannot cancel a new draft review on the same head', () => {
  assert.deepEqual(
    [...workflow.on.pull_request.types].sort(),
    ['opened', 'reopened', 'synchronize', 'converted_to_draft'].sort(),
  );
  assert.equal(workflow.concurrency['cancel-in-progress'], true);
  for (const [stop, start] of [
    [{ action: 'ready_for_review' }, 'converted_to_draft'],
    [{ action: 'closed', state: 'closed', draft: true }, 'reopened'],
  ]) {
    const late = githubContext(stop);
    const current = githubContext({ action: start, draft: true, runId: '502' });
    assert.equal(evaluate(preflight.if, { github: late }), 'false');
    assert.equal(evaluate(preflight.if, { github: current }), 'true');
    assert.equal(groupKey(workflow.concurrency.group, late), 'advisory-run-501-1');
    assert.equal(groupKey(workflow.concurrency.group, current), `advisory-pr-7-${'a'.repeat(40)}`);
    const lateDirect = runContext('direct', late);
    const currentDirect = runContext('direct', current);
    assert.equal(groupKey(pinned.concurrency.group, lateDirect, draftInputs),
      `hobby-review-${repository}-run-501-1`);
    assert.notEqual(groupKey(pinned.concurrency.group, lateDirect, draftInputs),
      groupKey(pinned.concurrency.group, currentDirect, draftInputs));
    assert.equal(evaluate(pinned.jobs.analyze.if, { github: lateDirect, inputs: draftInputs }), 'false');
  }
});

test('preflight outputs gate review and optional Linear context for all secret combinations', () => {
  assert.equal(review.needs, 'preflight');
  for (const openai of [false, true]) {
    for (const linear of [false, true]) {
      const { stepOutputs, outputs, summary, result } = runPreflight({
        OPENAI_API_KEY: openai ? 'openai-fixture' : '',
        LINEAR_API_KEY: linear ? 'linear-fixture' : '',
      });
      assert.equal(result.status, 0, result.stdout + result.stderr);
      assert.deepEqual(stepOutputs, openai ? { enabled: 'true', linear: String(linear) } : {});
      assert.equal(summary.includes('OPENAI_API_KEY is missing'), !openai);
      assert.equal(summary.includes('LINEAR_API_KEY is missing'), openai && !linear);

      const needs = { preflight: { outputs } };
      assert.equal(evaluate(review.if, { needs, github: githubContext({ draft: true }) }), String(openai));
      assert.equal(evaluate(review.with.linear_enabled, { needs }), String(openai && linear));
    }
  }
});

test('missing provider key skips review even when GitHub is unavailable', () => {
  const { result, stepOutputs, summary } = runPreflight({ OPENAI_API_KEY: '' }, { apiStatus: 1 });
  assert.equal(result.status, 0);
  assert.deepEqual(stepOutputs, {});
  assert.match(summary, /OPENAI_API_KEY is missing/);
});

test('preflight distinguishes valid skips from API or response errors', () => {
  const secrets = { OPENAI_API_KEY: 'openai-fixture' };
  for (const options of [
    { headSha: 'b'.repeat(40) },
    { draft: false },
    { state: 'closed' },
    { baseRef: 'other' },
    { headRepo: 'fork/project' },
  ]) {
    const pr = githubContext({ draft: true, ...options }).event.pull_request;
    const { stepOutputs, outputs, summary, result } = runPreflight(secrets, { response: JSON.stringify(pr) });
    assert.equal(result.status, 0, result.stdout + result.stderr);
    assert.deepEqual(stepOutputs, { enabled: 'false' });
    assert.match(summary, /Review skipped/);
    assert.equal(evaluate(review.if, {
      github: githubContext({ draft: true }), needs: { preflight: { outputs } },
    }), 'false');
  }
  for (const [response, apiStatus, message] of [
    ['fixture API detail', 1, /Could not read the live pull request/],
    ['malformed fixture API detail', 0, /invalid pull request response/],
    ['{"draft":false}', 0, /invalid pull request response/],
    ['', 0, /invalid pull request response/],
  ]) {
    const { stepOutputs, summary, result } = runPreflight(secrets, { response, apiStatus });
    assert.equal(result.status, 1);
    assert.deepEqual(stepOutputs, {});
    assert.equal(summary, '');
    assert.match(result.stdout, message);
    assert.doesNotMatch(result.stdout + result.stderr, /fixture API detail/);
  }
});

test('review rechecks the rerun actor even with a successful preflight result', () => {
  const needs = { preflight: { outputs: { enabled: 'true', linear: 'true', attempt: '1' } } };
  for (const triggeringActor of [maintainer, bot, outsider]) {
    const github = githubContext({ triggeringActor, draft: true });
    assert.equal(evaluate(review.if, { needs, github }), String(triggeringActor !== outsider));
  }
});

test('manual review accepts only the full ref of the default branch', () => {
  const workflows = [
    ['.github/workflows/review.yml', 'analyze'],
    ['examples/pr-review.yml', 'review'],
    ['examples/pr-review-github.yml', 'review'],
    ['examples/pr-review-linear.yml', 'review'],
    ['examples/pr-review-restricted.yml', 'review'],
  ];
  for (const [path, job] of workflows) {
    const { jobs } = parse(readFileSync(new URL('../../' + path, import.meta.url), 'utf8'));
    for (const [ref, refName, expected] of [
      ['refs/heads/main', 'main', 'true'],
      ['refs/tags/main', 'main', 'false'],
      ['refs/heads/feature', 'feature', 'false'],
    ]) {
      const github = {
        event_name: 'workflow_dispatch',
        ref,
        ref_name: refName,
        actor: maintainer,
        triggering_actor: maintainer,
        event: { repository: { default_branch: 'main' }, pull_request: { state: 'open', draft: false, head: { repo: { full_name: '' } }, base: { ref: 'main', repo: { full_name: '' } } } },
      };
      const context = {
        github,
        inputs: { c3d_label: '', pr_number: 7, draft_advisory_enabled: false, draft_advisory_base_ref: '' },
        vars: { REVIEW_ALLOWED_ACTORS: JSON.stringify([maintainer]) },
      };
      assert.equal(evaluate(jobs[job].if, context), expected, [path, ref].join(' '));
    }
  }
});

function groupKey(group, github, inputs = {}) {
  return group.replace(/\$\{\{([\s\S]*?)\}\}/g, (_, expression) =>
    evaluate(expression, { github, inputs }));
}

const loadWorkflow = path => parse(readFileSync(new URL('../../' + path, import.meta.url), 'utf8'));
const shared = loadWorkflow('.github/workflows/review.yml');
test('force is opt-in and both analysis jobs bind history to the trusted reviewer revision', () => {
  const force = shared.on.workflow_call.inputs.force_review;
  assert.equal(force.type, 'boolean');
  assert.equal(force.default, false);
  for (const job of [shared.jobs.analyze, shared.jobs.c3d]) {
    const env = job.steps.find(step => step.id === 'review').env;
    assert.equal(env.FORCE_REVIEW, '${{ inputs.force_review }}');
    assert.equal(env.REVIEWER_REVISION, '${{ job.workflow_sha }}');
    assert.equal(env.BUDGET_PREVIEW, '${{ inputs.budget_preview }}');
  }
  assert.ok(!JSON.stringify(shared.jobs.publish).includes('REVIEW_API_KEY'));
});

const pin = review.uses.split('@').at(-1);
assert.match(pin, /^[0-9a-f]{40}$/);
const pinned = parse(execFileSync('git', ['show', `${pin}:.github/workflows/review.yml`], {
  cwd: fileURLToPath(new URL('../../', import.meta.url)), encoding: 'utf8',
}));
const draftInputs = { draft_advisory_enabled: true, draft_advisory_base_ref: 'main', budget_preview: false };
const callers = ['pr-review', 'pr-review-linear', 'pr-review-github', 'pr-review-restricted']
  .map(name => [name, loadWorkflow(`examples/${name}.yml`)]);
function runContext(name, overrides = {}) {
  const github = githubContext();
  github.event.pull_request.number = 7;
  return {
    ...github, workflow: 'Review PR', event_name: 'pull_request',
    workflow_ref: `${repository}/.github/workflows/${name}.yml@refs/pull/7/merge`,
    run_id: '501', run_attempt: '1', ...overrides,
  };
}

test('same display names isolate callers and analysis while all publications share one queue', () => {
  const groups = new Set();
  const publish = shared.jobs.publish.concurrency;
  for (const [name, caller] of callers) {
    const github = runContext(name);
    for (const scope of [caller, shared].filter(item => item.concurrency)) {
      const {group, 'cancel-in-progress': cancel} = scope.concurrency;
      const key = groupKey(group, github);
      assert.equal(groupKey(group, {...github, run_id: '502'}), key);
      assert.equal(evaluate(cancel, {github}), 'true');
      groups.add(key);
    }
    assert.equal(groupKey(publish.group, github), `hobby-publish-${repository}-7`);
  }
  assert.equal(groups.size, 2 * callers.length - 1);
  assert.equal(publish.queue, 'max');
});

test('an ineligible restricted caller cannot cancel the unrestricted review', () => {
  const [basic, unrestricted] = callers[0];
  const [name, restricted] = callers.at(-1);
  const github = runContext(name);
  assert.equal(evaluate(restricted.jobs.review.if, {
    github, vars: { REVIEW_ALLOWED_ACTORS: JSON.stringify([outsider]) },
  }), 'false');
  assert.equal(evaluate(unrestricted.jobs.review.if, { github: runContext(basic) }), 'true');
  assert.equal(restricted.concurrency, undefined);
  assert.equal(evaluate(restricted.jobs.review.if, {
    github, vars: { REVIEW_ALLOWED_ACTORS: JSON.stringify([maintainer]) },
  }), 'true');
  assert.notEqual(groupKey(shared.concurrency.group, github),
    groupKey(shared.concurrency.group, runContext(basic)));
});

test('manual and retried runs are isolated by run and attempt', () => {
  for (const [name, caller] of callers) {
    for (const scope of [caller, shared].filter(item => item.concurrency)) {
      const {group, 'cancel-in-progress': cancel} = scope.concurrency;
      const keys = new Set([groupKey(group, runContext(name))]);
      for (const options of [
        {event_name: 'workflow_dispatch'}, {event_name: 'workflow_dispatch', run_id: '502'},
        {run_attempt: '2'}, {run_attempt: '3'},
      ]) {
        const github = runContext(name, options);
        assert.equal(evaluate(cancel, {github}), 'false');
        keys.add(groupKey(group, github));
      }
      assert.equal(keys.size, 5);
    }
  }
});

test('shared reviewer draft opt-in is off by default and gated', () => {
  assert.equal(shared.on.workflow_call.inputs.draft_advisory_enabled.default, false);
  assert.equal(shared.on.workflow_call.inputs.draft_advisory_base_ref.default, '');
  const analyze = shared.jobs.analyze;
  const draftGithub = () => ({
    event_name: 'pull_request', repository, run_attempt: '1',
    event: { action: 'opened', pull_request: { state: 'open', draft: true, head: { repo: { full_name: repository } }, base: { ref: 'main', repo: { full_name: repository } } } },
  });
  for (const [name, inputs, github, expected] of [
    ['draft opt-in admits trusted draft', { draft_advisory_enabled: true, draft_advisory_base_ref: 'main', pr_number: 0 }, draftGithub(), 'true'],
    ['draft opt-in off rejects draft', { draft_advisory_enabled: false, draft_advisory_base_ref: 'main', pr_number: 0 }, draftGithub(), 'false'],
    ['wrong base ref rejects draft', { draft_advisory_enabled: true, draft_advisory_base_ref: 'master', pr_number: 0 }, draftGithub(), 'false'],
    ['fork head rejects draft', { draft_advisory_enabled: true, draft_advisory_base_ref: 'main', pr_number: 0 }, {...draftGithub(), event: { action: 'opened', pull_request: { state: 'open', draft: true, head: { repo: { full_name: 'x/y' } }, base: { ref: 'main', repo: { full_name: repository } } } }}, 'false'],
    ['opt-in rejects ready PR', { draft_advisory_enabled: true, draft_advisory_base_ref: 'main', pr_number: 0 }, {...draftGithub(), event: { action: 'ready_for_review', pull_request: { state: 'open', draft: false, head: { repo: { full_name: repository } }, base: { ref: 'main', repo: { full_name: repository } } } }}, 'false'],
    ['opt-in rejects manual dispatch', { draft_advisory_enabled: true, draft_advisory_base_ref: 'main', pr_number: 7 }, { event_name: 'workflow_dispatch', run_attempt: '1', ref: 'refs/heads/main', ref_name: 'main', event: { repository: { default_branch: 'main' }, pull_request: { state: 'open', draft: true, head: { repo: { full_name: repository } }, base: { ref: 'main', repo: { full_name: repository } } } } }, 'false'],
    ['opt-out admits ready PR as before', { draft_advisory_enabled: false, draft_advisory_base_ref: '', pr_number: 0 }, {...draftGithub(), event: { action: 'ready_for_review', pull_request: { state: 'open', draft: false, head: { repo: { full_name: repository } }, base: { ref: 'main', repo: { full_name: repository } } } }}, 'true'],
    ['opt-out rejects draft as before', { draft_advisory_enabled: false, draft_advisory_base_ref: '', pr_number: 0 }, draftGithub(), 'false'],
    ['opt-in rejects rerun attempt 2', { draft_advisory_enabled: true, draft_advisory_base_ref: 'main', pr_number: 0 }, {...draftGithub(), run_attempt: '2'}, 'false'],
    ['opt-out admits ready rerun attempt 2 as before', { draft_advisory_enabled: false, draft_advisory_base_ref: '', pr_number: 0 }, {...draftGithub(), run_attempt: '2', event: { action: 'ready_for_review', pull_request: { state: 'open', draft: false, head: { repo: { full_name: repository } }, base: { ref: 'main', repo: { full_name: repository } } } }}, 'true'],
  ]) {
    assert.equal(evaluate(analyze.if, { github, inputs: { c3d_label: '', ...inputs } }), expected, name);
  }
  assert.equal(review.with.draft_advisory_enabled, true);
  assert.equal(review.with.draft_advisory_base_ref, 'main');
});

test('repository caller pins the immutable shared revision and passes only defined inputs', () => {
  assert.equal(review.uses, `${repository}/.github/workflows/review.yml@${pin}`);
  const defined = pinned.on.workflow_call.inputs;
  assert.equal(review.with.review_mode ?? defined.review_mode.default, 'deep');
  assert.equal(review.with.review_turns ?? defined.review_turns.default, 3);
  assert.equal(pinned.jobs.analyze.outputs.base_ref_hash, '${{ steps.review.outputs.base_ref_hash }}');
  assert.equal(pinned.jobs.publish.steps.at(-1).env.BASE_REF_HASH, '${{ needs.analyze.outputs.base_ref_hash }}');
  for (const key of Object.keys(review.with)) {
    assert.ok(key in defined, `${key} is not defined by the pinned shared workflow at ${pin}`);
  }
  for (const job of [pinned.jobs.analyze, pinned.jobs.publish]) {
    const checkoutIndex = job.steps.findIndex(step => step.uses?.startsWith('actions/checkout@'));
    const checkout = job.steps[checkoutIndex];
    assert.equal(checkout.with.repository, '${{ job.workflow_repository }}');
    assert.equal(checkout.with.ref, '${{ job.workflow_sha }}');
    assert.equal(checkout.with['persist-credentials'], false);
    const verification = job.steps[checkoutIndex + 1];
    assert.equal(verification.env.REVISION, '${{ job.workflow_sha }}');
    assert.equal(verification.run, 'test "$(git rev-parse HEAD)" = "$REVISION"');
  }
});

test('out-of-order draft starts are head-scoped in the caller and pinned reviewer', () => {
  const older = githubContext({ action: 'synchronize', draft: true, headSha: 'b'.repeat(40) });
  const newer = githubContext({ action: 'synchronize', draft: true, runId: '502' });
  for (const [group, context] of [
    [workflow.concurrency.group, github => github],
    [pinned.concurrency.group, github => runContext('advisory-review', github)],
  ]) {
    const key = github => groupKey(group, context(github), draftInputs);
    assert.notEqual(key(older), key(newer));
    assert.equal(key(newer), key({ ...newer, run_id: '503' }));
  }
  for (const options of [{ headRepo: 'fork/project' }, { baseRef: 'other' }, { runAttempt: '2' }]) {
    const github = runContext('direct', githubContext({ draft: true, ...options }));
    assert.equal(evaluate(pinned.jobs.analyze.if, { github, inputs: draftInputs }), 'false');
    assert.equal(groupKey(pinned.concurrency.group, github, draftInputs),
      `hobby-review-${repository}-run-501-${github.run_attempt}`);
  }
});

test('the pinned publisher rejects draft retries with retained analysis', () => {
  const needs = { analyze: { outputs: { comment: 'retained output' } } };
  const github = runContext('direct', githubContext({ draft: true }));
  const publish = (ctx, inputs, outputs = needs) =>
    evaluate(pinned.jobs.publish.if, { github: ctx, inputs, needs: outputs });
  assert.equal(publish(github, draftInputs), 'true');
  assert.equal(publish({ ...github, run_attempt: '2' }, draftInputs), 'false');
  assert.equal(publish(github, { ...draftInputs, budget_preview: true }), 'false');
  assert.equal(publish(github, draftInputs, { analyze: { outputs: { comment: '' } } }), 'false');
  for (const ctx of [
    runContext('direct', githubContext({ action: 'ready_for_review', runAttempt: '2' })),
    runContext('direct', { event_name: 'workflow_dispatch', run_attempt: '2', ref: 'refs/heads/main',
      event: { repository: { default_branch: 'main' }, pull_request: {} } }),
  ]) {
    const inputs = { budget_preview: false, pr_number: 7 };
    assert.equal(evaluate(pinned.jobs.analyze.if, { github: ctx, inputs }), 'true');
    assert.equal(publish(ctx, inputs), 'true');
  }
});

test('only running CI jobs are named test', () => {
  const ci = loadWorkflow('.github/workflows/test.yml');
  const job = ci.jobs['run-tests'];
  assert.equal(ci.jobs.test, undefined);
  assert.ok(ci.on.pull_request.types.includes('ready_for_review'));
  assert.deepEqual(ci.on.push.branches, ['main']);
  for (const [github, runs, name] of [
    [runContext('test', githubContext({ draft: true })), 'false', 'tests deferred (draft)'],
    [runContext('test', githubContext({ action: 'ready_for_review' })), 'true', 'test'],
    [runContext('test', { event_name: 'push', event: {} }), 'true', 'test'],
  ]) {
    assert.equal(evaluate(job.if, { github }), runs);
    assert.equal(evaluate(job.name, { github }), name);
  }
});

test('repository caller enables expanded evidence within its input budget', () => {
  assert.equal(review.with.expanded_context, true);
  assert.equal(review.with.max_input_tokens, 80000);
  assert.equal(review.with.workflow_repository_allowlist, undefined);
});

test('valid C3D calls use one disposable job, and invalid deadlines fail before runner assignment', () => {
  const { analyze, publish, c3d, c3d_deadline_error: deadlineError } = shared.jobs;
  assert.deepEqual(Object.keys(shared.jobs).sort(), ['analyze', 'c3d', 'c3d_deadline_error', 'publish']);
  assert.equal(shared.on.workflow_call.inputs.c3d_enabled.default, false);
  assert.equal(shared.on.workflow_call.inputs.c3d_label.default, '');
  assert.equal(shared.on.workflow_call.inputs.c3d_startup_deadline.default, '');
  assert.equal(c3d.outputs, undefined);
  assert.deepEqual(c3d.permissions, {contents: 'read', checks: 'read', 'pull-requests': 'write'});
  assert.equal(c3d['runs-on'], '${{ inputs.c3d_label }}');
  const valid = 'c3d-' + 'a1'.repeat(16);
  const inputs = {c3d_enabled:true, c3d_label:valid, c3d_startup_deadline:'1800000000', draft_advisory_enabled:true,
    draft_advisory_base_ref:'main', budget_preview:false, github_issues_enabled:false};
  const github = {...githubContext({draft:true}), event_name:'pull_request', workflow_ref: `${repository}/.github/workflows/draft.yml@refs/pull/7/merge`};
  const preview = {...inputs, budget_preview:true};
  assert.equal(c3d.concurrency.queue, publish.concurrency.queue);
  assert.equal(groupKey(c3d.concurrency.group, github, inputs), groupKey(publish.concurrency.group, github, inputs));
  assert.notEqual(groupKey(c3d.concurrency.group, github, preview), groupKey(publish.concurrency.group, github, inputs));
  assert.notEqual(groupKey(shared.concurrency.group, github, preview), groupKey(shared.concurrency.group, github, inputs));
  const needs = {analyze: {outputs: {comment:'old'}}};
  for (const [changes, allowed] of [
    [{},true], [{c3d_label:''},false], [{c3d_label:'ubuntu-latest'},false],
    [{c3d_label:'swarm-launcher'},false], [{c3d_enabled:false},false],
    [{draft_advisory_enabled:false},false], [{draft_advisory_base_ref:'other'},false],
    [{github_issues_enabled:true},false],
  ]) {
    const c = {github, needs, inputs: {...inputs,...changes}};
    assert.equal(evaluate(c3d.if, c), String(allowed));
    for (const job of [analyze,publish]) assert.equal(evaluate(job.if, c), 'false');
    assert.equal(evaluate(deadlineError.if, c), 'false');
  }
  for (const deadline of [
    '', 'bad-value', '1800000000000', '-1800000000', '+1800000000',
    '1.8e9', '18E08', '1800000000.0', '1800000000.5', '01800000000',
    ' 1800000000', '1800000000 ', '1800000000\n', '1800\t000000',
    '0x6b49d200', '999999999', '10000000000',
  ]) {
    const broken = {...inputs, c3d_startup_deadline:deadline};
    const context = {github, needs, inputs:broken};
    assert.equal(evaluate(c3d.if, context), 'false');
    assert.equal(evaluate(deadlineError.if, context), 'true');
    for (const job of [analyze,publish]) assert.equal(evaluate(job.if, context), 'false');
    assert.notEqual(groupKey(shared.concurrency.group, github, broken), groupKey(shared.concurrency.group, github, inputs));
  }
  for (const deadline of ['1000000000', '9999999999']) {
    const context = {github, inputs:{...inputs,c3d_startup_deadline:deadline}};
    assert.equal(evaluate(c3d.if, context), 'true');
    assert.equal(evaluate(deadlineError.if, context), 'false');
  }
  for (const change of [{runAttempt:'2'}, {headRepo:'fork/r'}, {draft:false}, {state:'closed'}]) {
    const rejected = {...github,...githubContext({draft:true,...change})};
    assert.equal(evaluate(c3d.if, {github:rejected,inputs}), 'false');
    assert.equal(evaluate(deadlineError.if, {github:rejected,inputs:{...inputs,c3d_startup_deadline:''}}), 'false');
  }
  assert.deepEqual(deadlineError.permissions, {});
  const diagnostic = spawnSync('bash', ['-e','-c',deadlineError.steps[0].run], {encoding:'utf8'});
  assert.equal(diagnostic.status, 1);
  assert.match(diagnostic.stdout, /::error::.*c3d_startup_deadline/);
  for (const label of [valid, '', 'self-hosted', valid.toUpperCase(), valid + '\nextra=1',
    valid + 'f', 'c3d-' + 'g'.repeat(32)]) {
    const check = spawnSync('bash', ['-e','-c',c3d.steps[0].run], {env:{LABEL:label}});
    assert.equal(check.status === 0, label === valid);
  }
  assert.deepEqual(c3d.steps.slice(1,4),analyze.steps.slice(0,3));
  assert.deepEqual(c3d.steps.slice(4).map(s=>s.id), ['preflight','review','comment']);
  assert.equal(c3d.env.C3D_STARTUP_DEADLINE, '${{ inputs.c3d_startup_deadline }}');
  assert.deepEqual(c3d.steps.filter(s=>s.env?.REVIEW_API_KEY || s.env?.LINEAR_API_KEY).map(s=>s.id),['review']);
  const { env } = c3d.steps.find(s => s.id === 'review');
  assert.equal(evaluate(env.LINEAR_ENABLED, { inputs: {...inputs, linear_enabled:true}, secrets:{} }), 'true');
  assert.equal(c3d.steps.at(-1).env.COMMENT, undefined);
  assert.equal(c3d.steps.at(-1).run.includes('publish-local'), true);
});
