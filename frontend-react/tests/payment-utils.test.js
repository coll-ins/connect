import assert from 'node:assert/strict';
import test from 'node:test';
import { paystackCheckoutUrl } from '../src/utils/payment.js';

test('only Paystack checkout pages over https are followed', () => {
  assert.equal(paystackCheckoutUrl('https://checkout.paystack.com/abc'), 'https://checkout.paystack.com/abc');
  assert.equal(paystackCheckoutUrl('https://paystack.com/pay/x'), 'https://paystack.com/pay/x');
  for (const bad of ['http://checkout.paystack.com/abc', 'https://paystack.com.evil.example/x',
    'https://evilpaystack.com/x', 'javascript:alert(1)', '', undefined, '/passenger']) {
    assert.throws(() => paystackCheckoutUrl(bad), /not Paystack/, String(bad));
  }
});
