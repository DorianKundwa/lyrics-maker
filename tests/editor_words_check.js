// Run by tests/test_audit_fixes.py: editor edits must keep words in step.
const assert = require('assert');
const path = require('path');

global.window = global;
global.document = { getElementById: () => null };
require(path.join(__dirname, '..', 'static', 'lyric_editor.js'));
const LE = window.LE;

const words = (text, start, step) => text.split(' ').map((word, i) =>
  ({ word, start: start + i * step, end: start + (i + 1) * step }));
const line = (text, start, step) => {
  const end = start + text.split(' ').length * step;
  return { text, start, end, orig_start: start, orig_end: end, words: words(text, start, step) };
};
const starts = seg => seg.words.map(w => w.start);
const reset = () => { LE.segments = [line('a b c d', 10, 1), line('e f g h', 16, 0.5)]; };

reset();
LE.shiftAll(1);
assert.deepStrictEqual(starts(LE.segments[0]), [11, 12, 13, 14]);
assert.strictEqual(LE.segments[0].orig_start, 11);   // renderer must not move them again

reset();
LE.splitSegment(0, 12);
assert.strictEqual(LE.segments[0].text, 'a b');
assert.strictEqual(LE.segments[1].text, 'c d');
assert.deepStrictEqual(starts(LE.segments[0]), [10, 11]);
assert.deepStrictEqual(starts(LE.segments[1]), [12, 13]);
assert.strictEqual(LE.segments[1].orig_end, 14);

reset();
LE.mergeNextSegment(0);
assert.deepStrictEqual(starts(LE.segments[0]), [10, 11, 12, 13, 16, 16.5, 17, 17.5]);
assert.strictEqual(LE.segments[0].orig_end, 18);

// Resizing a line rescales its words once, however often the views refresh.
reset();
LE.segments[0].end = 12;
LE.notify();
LE.notify();
assert.deepStrictEqual(starts(LE.segments[0]), [10, 10.5, 11, 11.5]);

reset();
LE.segments[0].text = 'something else';
assert.strictEqual(LE.wordsMatchText(LE.segments[0]), false);

LE.undo();
console.log('ok');
