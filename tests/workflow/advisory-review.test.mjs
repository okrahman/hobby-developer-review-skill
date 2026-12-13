import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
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
  draft = false,
  author = maintainer,
  actor = maintainer,
  triggeringActor = actor,
} = {}) {
  return {
    repository: repo,
    run_attempt: '1',
    run_id: '501',
    actor,
    triggering_actor: triggeringActor,
    event: {
      action,
      pull_request: {
        number: 7,
        draft,
        head: { repo: { full_name: headRepo } },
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
      Object.entries(step.env).map(([key, source]) => [key, evaluate(source, { secrets })]),
    );

    execFileSync('bash', ['--noprofile', '--norc', '-e', '-c', step.run], {
      env: {
        PATH: process.env.PATH,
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
        key, evaluate(source, { steps: { keys: { outputs: stepOutputs } } }),
      ]),
    );
    return { stepOutputs, outputs, summary: readFileSync(summary, 'utf8') };
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
}

test('eligible events admit both trusted accounts', () => {
  for (const action of ['opened', 'ready_for_review']) {
    for (const actor of [maintainer, bot]) {
      const github = githubContext({ action, author: actor, actor });
      assert.equal(evaluate(preflight.if, { github }), 'true', [action, actor].join(' '));
      assert.equal(groupKey(workflow.concurrency.group, github), 'advisory-pr-7');
      assert.equal(groupKey(workflow.concurrency.group, {...github, run_attempt: '2'}),
        'advisory-run-501-2');
    }
  }
});

test('preflight rejects drafts, forks and untrusted actors independently', () => {
  const scenarios = {
    draft: { draft: true },
    fork: { headRepo: 'another-owner/hobby-developer-review-skill' },
    'other repository': { repo: 'another-owner/hobby-developer-review-skill' },
    'untrusted author': { author: outsider },
    'untrusted original actor': { actor: outsider, triggeringActor: maintainer },
    'untrusted rerun actor': { triggeringActor: outsider },
    reopened: { action: 'reopened' },
  };
  for (const [name, options] of Object.entries(scenarios)) {
    const github = githubContext({ action: 'ready_for_review', ...options });
    assert.equal(evaluate(preflight.if, { github }), 'false', name);
    assert.equal(groupKey(workflow.concurrency.group, github), 'advisory-run-501-1', name);
  }
});

test('pushes, draft conversions and closure cancel without starting another review', () => {
  const cancellationEvents = ['synchronize', 'converted_to_draft', 'closed'];
  assert.deepEqual(
    [...workflow.on.pull_request.types].sort(),
    ['opened', 'ready_for_review', ...cancellationEvents].sort(),
  );
  assert.equal(workflow.concurrency['cancel-in-progress'], true);
  for (const action of cancellationEvents) {
    const github = githubContext({action, actor: outsider});
    assert.equal(groupKey(workflow.concurrency.group, github), 'advisory-pr-7');
    assert.equal(evaluate(preflight.if, { github }), 'false', action);
  }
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
      assert.equal(evaluate(review.if, { needs, github: githubContext() }), String(openai));
      assert.equal(evaluate(review.with.linear_enabled, { needs }), String(openai && linear));
    }
  }
});

test('review rechecks the rerun actor even with a successful preflight result', () => {
  const needs = { preflight: { outputs: { enabled: 'true', linear: 'true' } } };
  for (const triggeringActor of [maintainer, bot, outsider]) {
    const github = githubContext({ triggeringActor });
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
        event: { repository: { default_branch: 'main' } },
      };
      const context = {
        github,
        inputs: { pr_number: 7 },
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

test('repository caller enables expanded evidence within its input budget', () => {
  assert.equal(review.with.expanded_context, true);
  assert.equal(review.with.max_input_tokens, 80000);
  assert.equal(review.with.workflow_repository_allowlist, undefined);
});
