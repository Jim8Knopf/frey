const assert = require('assert');
const { patchVolumeGuard } = require('../files/readmeabook-bilingual');

// The upstream guard, verbatim from the pinned bundle. `a` is the set of volume
// numbers named in the RELEASE title, `b` the volume the REQUEST asks for; both
// are plain decimal strings by the time they reach here.
const original = 'if(a.size>1||0===a.size&&null===b)return!1;';
const patched = patchVolumeGuard(original, false);

// Returns false where the matcher rejects the release, true where it accepts.
const accepts = new Function('a', 'b', `${patched}return true;`);

// The 2026-12-12 fault: "The Order of Architects Book 10" was accepted for
// requests for Books 2, 5 and 11, which then read as owned and played Book 10.
assert.strictEqual(accepts(new Set(['10']), '2'), false, 'Book 10 must not satisfy a request for Book 2');
assert.strictEqual(accepts(new Set(['10']), '5'), false, 'Book 10 must not satisfy a request for Book 5');
assert.strictEqual(accepts(new Set(['10']), '11'), false, 'Book 10 must not satisfy a request for Book 11');
assert.strictEqual(accepts(new Set(['5']), '7'), false, "The Hunter's Code Book 5 must not satisfy Book 7");

// The volume that was actually asked for still matches.
assert.strictEqual(accepts(new Set(['10']), '10'), true, 'the requested volume must still be accepted');
assert.strictEqual(accepts(new Set(['4']), '4'), true, 'single-volume match must still be accepted');

// Cases upstream already decided, which this patch must not disturb.
assert.strictEqual(accepts(new Set(['1', '2']), '1'), false, 'a box set naming several volumes stays rejected');
assert.strictEqual(accepts(new Set(), null), false, 'no volume anywhere stays rejected');
assert.strictEqual(accepts(new Set(), '2'), true, 'a release naming no volume is still upstream\'s call');
// b is null both when the request has no seriesPart and when the release's
// words are fully accounted for by the requested title -- a legitimate match
// for a standalone book, so a named volume alone must not reject it.
assert.strictEqual(accepts(new Set(['3']), null), true, 'a standalone match is not a conflict');

// Leading zeros are stripped upstream before this point, so a padded release
// number and the requested one compare equal rather than silently mismatching.
assert.strictEqual(accepts(new Set(['7']), '7'), true, 'normalized numbers compare equal');

// Fail closed: never patch a bundle whose matcher has moved.
assert.throws(() => patchVolumeGuard('unexpected', false), /volume guard code was not unique/);
assert.throws(() => patchVolumeGuard(original), /volume-guard bundle/);

// Mutation check: the guard must be what does the rejecting, not the wrapper.
assert.strictEqual(new Function('a', 'b', `${original}return true;`)(new Set(['10']), '2'), true,
  'the unpatched bundle accepts the wrong volume -- that is the bug being fixed');

console.log('ReadMeABook volume guard tests passed');
