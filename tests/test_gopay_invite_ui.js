const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');
const context = vm.createContext({ document: {
    addEventListener() {}, getElementById() { return { addEventListener() {} }; }
}, window: {} });
vm.runInContext(fs.readFileSync('app/static/js/redeem.js', 'utf8'), context);

test('pending invitation messages survive the generic HTTP 409 fallback', () => {
    for (const message of [
        '邀请结果待核对，已保留席位和原请求，不重复邀请',
        '原邀请结果仍待核对，未重复发送邀请',
        '标准席位兑换结果待核对，请勿重复提交其他邮箱'
    ]) {
        for (const status of [409, 500]) {
            assert.equal(context.getFriendlyRedeemErrorMessage(message, status), message);
        }
    }
});

test('a definite rejected invitation is not rewritten as a full Team', () => {
    const message = '上游拒绝标准席位邀请（HTTP 403），兑换码未消耗';
    assert.equal(context.getFriendlyRedeemErrorMessage(message, 409), message);
    assert.match(context.getFriendlyRedeemErrorMessage('该 Team 已满', 409), /席位已满/);
});
