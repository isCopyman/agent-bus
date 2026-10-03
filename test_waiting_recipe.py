"""Execute the generated Codex recipe against synthetic tools, without waiting."""
import json
import re
import shutil
import subprocess
import unittest

from agent_bus.skill import REFERENCE_MD


class WaitingRecipeTests(unittest.TestCase):
    def test_outer_window_leaves_at_least_one_minute_for_receive_cleanup(self):
        recipe = re.search(r"```javascript\n(.*?)\n  ```", REFERENCE_MD["waiting.md"], re.S)[1]
        pragma = json.loads(re.search(r"// @exec: (\{[^\n]+\})", recipe)[1])
        bus_seconds = int(re.search(r"bus recv[^\n]+--timeout (\d+)", recipe)[1])
        self.assertGreaterEqual(pragma["yield_time_ms"], bus_seconds * 1000 + 60000)

    @unittest.skipUnless(shutil.which("node"), "Node is needed to execute the JavaScript recipe")
    def test_single_exec_recipe_preserves_every_output_chunk(self):
        recipe = re.search(r"```javascript\n(.*?)\n  ```", REFERENCE_MD["waiting.md"], re.S)[1]
        harness = r"""
        const assert = require('node:assert/strict');
        const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
        const run = new AsyncFunction('tools', 'store', 'text', JSON.parse(process.argv[1]));
        (async () => {
          for (const outputs of [
            [{output:'immediate',exit_code:0}],
            [{output:'first\n',session_id:42},{output:'',session_id:42},
             {output:'middle\n',session_id:42},{output:'last\n',exit_code:2}]
          ]) {
            const pending = outputs.slice(), stored = [], emitted = [];
            let starts = 0;
            const tools = {
              exec_command: async args => { starts++; return pending.shift(); },
              write_stdin: async args => {
                assert.equal(args.session_id,42); assert.equal(args.chars,'');
                return pending.shift();
              }
            };
            await run(tools, (key, value) => stored.push(value), value => emitted.push(value));
            assert.equal(starts,1); assert.equal(pending.length,0); assert.equal(emitted.length,1);
            const combined = outputs.map(r=>r.output).join('');
            assert.equal(emitted[0].output,combined);
            assert.equal(emitted[0].exit_code,outputs.at(-1).exit_code);
            assert.equal(stored.at(-1).session_id,undefined);
            assert.equal(stored.at(-1).output,combined);
            if (outputs.length>1) assert.equal(stored[0].session_id,42);
          }
        })().catch(error=>{console.error(error);process.exitCode=1});
        """
        result = subprocess.run(["node", "-e", harness, json.dumps(recipe)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
