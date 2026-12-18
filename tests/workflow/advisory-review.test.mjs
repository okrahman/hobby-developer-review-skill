import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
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
  const expression = source.replace(/^\$\{\{([\s\S]*)\}\}$/, '$1').trim();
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
  runAttempt = '1',
  draft = false,
  author = maintainer,
  actor = maintainer,
  triggeringActor = actor,
} = {}) {
  return {
    repository: repo,
    run_attempt: runAttempt,
    run_id: '501',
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

function runPreflight(secrets) {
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
    writeFileSync(ghStub, "#!/bin/sh\ncat <<'JSON'\n" + JSON.stringify({number:7,state:'open',draft:true,base:{ref:'main',repo:{full_name:repository}},head:{sha:'a'.repeat(40),repo:{full_name:repository}}}) + "\nJSON\n", { mode: 0o755 });
    execFileSync('bash', ['--noprofile', '--norc', '-e', '-c', step.run], {
      env: {
        PATH: `${bin}:${process.env.PATH}`,
        GITHUB_REPOSITORY: repository,
        ...flags,
        GITHUB_OUTPUT: output,
        GITHUB_STEP_SUMMARY: summary,
      },
    });

    const stepOutputs = Object.fromEntries(
      readFileSync(output, 'utf8').split('\n').filter(Boolean).map(line => line.split('=')),
    );
    const outputs = Object.fromEntries(
      Object.entries(preflight.outputs).map(([key, source]) => [
        key, evaluate(source, { steps: { keys: { outputs: stepOutputs } }, github: githubContext({ draft: true }) }),
      ]),
    );
    return { stepOutputs, outputs, summary: readFileSync(summary, 'utf8') };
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
  };
  for (const [name, options] of Object.entries(scenarios)) {
    const github = githubContext({ action: 'opened', ...options });
    assert.equal(evaluate(preflight.if, { github }), 'false', name);
    if (!['ready', 'closed'].includes(name)) {
      assert.equal(groupKey(workflow.concurrency.group, github),
        `advisory-run-501-${github.run_attempt}`, name);
    }
  }
});

test('pushes, draft conversions, readiness and closure cancel without starting another review', () => {
  const cancellationEvents = ['synchronize', 'converted_to_draft', 'closed'];
  assert.deepEqual(
    [...workflow.on.pull_request.types].sort(),
    ['opened', 'reopened', 'ready_for_review', ...cancellationEvents].sort(),
  );
  assert.equal(workflow.concurrency['cancel-in-progress'], true);
  for (const action of ['synchronize', 'converted_to_draft']) {
    const github = githubContext({action, actor: outsider, triggeringActor: outsider, draft: true});
    assert.equal(groupKey(workflow.concurrency.group, github), 'advisory-run-501-1',
      `${action} by a non-allowlisted actor cannot cancel an in-flight review`);
    assert.equal(evaluate(preflight.if, { github }), 'false', action);
  }
  const closed = githubContext({action: 'closed', state: 'closed', actor: outsider, triggeringActor: outsider, draft: true});
  assert.equal(groupKey(workflow.concurrency.group, closed), `advisory-pr-7-${'a'.repeat(40)}`);
  assert.equal(evaluate(preflight.if, { github: closed }), 'false', 'closed starts no review');
  const ready = githubContext({action: 'ready_for_review', actor: maintainer, draft: false});
  assert.equal(groupKey(workflow.concurrency.group, ready), `advisory-pr-7-${'a'.repeat(40)}`);
  assert.equal(evaluate(preflight.if, { github: ready }), 'false', 'ready starts no review');
  const readyOutsider = githubContext({action: 'ready_for_review', actor: outsider, triggeringActor: outsider, draft: false});
  assert.equal(groupKey(workflow.concurrency.group, readyOutsider), `advisory-pr-7-${'a'.repeat(40)}`,
    'a non-allowlisted collaborator marking ready still cancels the current head review');
  assert.equal(evaluate(preflight.if, { github: readyOutsider }), 'false',
    'ready starts no review for a non-allowlisted actor');
  const readyFork = githubContext({action: 'ready_for_review', actor: outsider, triggeringActor: outsider, draft: false, headRepo: 'another-owner/hobby-developer-review-skill'});
  assert.equal(groupKey(workflow.concurrency.group, readyFork), 'advisory-run-501-1',
    'ready for an unrelated fork PR stays out of the cancellation group');
  const older = githubContext({action: 'synchronize', actor: maintainer, draft: true, headSha: 'b'.repeat(40)});
  const newer = githubContext({action: 'synchronize', actor: maintainer, draft: true, headSha: 'a'.repeat(40)});
  assert.notEqual(groupKey(workflow.concurrency.group, older), groupKey(workflow.concurrency.group, newer),
    'a late older synchronize cannot cancel the newer head review');
  assert.equal(groupKey(workflow.concurrency.group, newer),
    groupKey(workflow.concurrency.group, githubContext({action: 'synchronize', actor: maintainer, draft: true})),
    'duplicate delivery for the same head shares its group');
});

test('preflight outputs gate review and optional Linear context for all secret combinations', () => {
  assert.equal(review.needs, 'preflight');
  for (const openai of [false, true]) {
    for (const linear of [false, true]) {
      const { stepOutputs, outputs, summary } = runPreflight({
        OPENAI_API_KEY: openai ? 'openai-fixture' : '',
        LINEAR_API_KEY: linear ? 'linear-fixture' : '',
      });
      assert.deepEqual(stepOutputs, openai ? { enabled: 'true', linear: String(linear) } : {});
      assert.equal(summary.includes('OPENAI_API_KEY is missing'), !openai);
      assert.equal(summary.includes('LINEAR_API_KEY is missing'), openai && !linear);

      const needs = { preflight: { outputs } };
      assert.equal(evaluate(review.if, { needs, github: githubContext({ draft: true }) }), String(openai));
      assert.equal(evaluate(review.with.linear_enabled, { needs }), String(openai && linear));
    }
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
        inputs: { pr_number: 7, draft_advisory_enabled: false, draft_advisory_base_ref: '' },
        vars: { REVIEW_ALLOWED_ACTORS: JSON.stringify([maintainer]) },
      };
      assert.equal(evaluate(jobs[job].if, context), expected, [path, ref].join(' '));
    }
  }
});

function groupKey(group, github) {
  return group.replace(/\$\{\{([\s\S]*?)\}\}/g, (_, expression) =>
    evaluate(expression, { github, inputs: {} }));
}

const loadWorkflow = path => parse(readFileSync(new URL('../../' + path, import.meta.url), 'utf8'));
const shared = loadWorkflow('.github/workflows/review.yml');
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
    assert.equal(evaluate(analyze.if, { github, inputs }), expected, name);
  }
  assert.equal(review.with.draft_advisory_enabled, true);
  assert.equal(review.with.draft_advisory_base_ref, 'main');
});

test('repository caller pins the immutable shared revision and passes only defined inputs', () => {
  assert.match(review.uses, /@[0-9a-f]{40}$/);
  const pin = review.uses.split('@').at(-1);
  const root = fileURLToPath(new URL('../../', import.meta.url));
  const pinned = parse(execFileSync('git', ['show', `${pin}:.github/workflows/review.yml`], { cwd: root, encoding: 'utf8' }));
  const defined = pinned.on.workflow_call.inputs;
  for (const key of Object.keys(review.with)) {
    assert.ok(key in defined, `${key} is not defined by the pinned shared workflow at ${pin}`);
  }
  const pinnedAnalyzeIf = String(pinned.jobs.analyze.if);
  assert.ok(pinnedAnalyzeIf.includes('inputs.draft_advisory_enabled'), 'pinned workflow must implement the draft opt-in');
  assert.ok((pinnedAnalyzeIf.match(/!inputs\.draft_advisory_enabled/g) || []).length >= 2,
    'pinned workflow must keep legacy ready and manual branches behind draft mode off');
});

test('repository caller enables expanded evidence within its input budget', () => {
  assert.equal(review.with.expanded_context, true);
  assert.equal(review.with.max_input_tokens, 80000);
  assert.equal(review.with.workflow_repository_allowlist, undefined);
});
