import assert from 'node:assert/strict'
import test from 'node:test'
import { localCommandOutcome } from '../src/localWorkspaceModel.ts'

test('a parent exit zero with owned descendants timing out is shown as timeout', () => {
  // Real fixture shape: parent exited 0, inherited stdout kept descendants open,
  // runner hit its deadline and closed the owned process job (2027 ms).
  const receipt = { status: 'timed_out', exit_code: 0, timeout: 2, duration_ms: 2027 }
  assert.match(localCommandOutcome(receipt), /超时/)
  assert.doesNotMatch(localCommandOutcome(receipt), /正常退出/)
})

test('failed and interrupted receipts cannot become successful solely from exit zero', () => {
  assert.match(localCommandOutcome({ status: 'failed', exit_code: 0 }), /失败/)
  assert.match(localCommandOutcome({ status: 'interrupted', exit_code: 0 }), /中断/)
  assert.doesNotMatch(localCommandOutcome({ status: 'failed', exit_code: 0 }), /正常退出/)
  assert.doesNotMatch(localCommandOutcome({ status: 'interrupted', exit_code: 0 }), /正常退出/)
})

test('a passed command that changed candidate source still requires new verification', () => {
  const receipt = { status: 'passed', exit_code: 0, verification_eligible: false,
    candidate_fingerprint: null, before_fingerprint: 'old', after_fingerprint: 'new' }
  assert.match(localCommandOutcome(receipt), /候选已改变.*重新验证/)
  assert.doesNotMatch(localCommandOutcome(receipt), /正常退出/)
  assert.equal(localCommandOutcome({ status: 'passed', exit_code: 0, verification_eligible: true }), '命令正常退出')
})
