"""Image-stage CLI tests with fake callbacks, no Docker/network/package effects."""
import contextlib
import io
from pathlib import Path
import unittest
from unittest import mock
from bootstrap import install, foundation_images as images
from bootstrap.tests.test_foundation_images import Docker, SOURCE
from bootstrap.tests import test_install as setup_tests


class ImageCliTests(unittest.TestCase):
    def test_exact_approval_and_decline_have_no_hidden_effects(self):
        for answer in ('no', 'DOWNLOAD', '', None, 'approve'):
            docker = Docker()
            proposed = images.plan(SOURCE, runtime=docker)
            output = io.StringIO()
            approve = answer == 'approve'
            def prompt(label):
                self.assertIn(proposed['approval'], label)
                self.assertIn(proposed['missing'][0], output.getvalue())
                if answer is None:
                    raise EOFError
                return proposed['approval'] if approve else answer
            with mock.patch.object(images, 'Runtime', return_value=docker), \
                 mock.patch('builtins.input', side_effect=prompt), contextlib.redirect_stdout(output):
                try:
                    result = install._acquire_images()
                except EOFError:
                    result = None
            self.assertEqual(result, 'acquired' if approve else None)
            self.assertEqual(sum(c[0][1] == 'pull' for c in docker.calls), 5 if approve else 0)
            self.assertIn('network', output.getvalue())
            self.assertIn('disk', output.getvalue())

    def test_present_images_need_no_prompt_and_no_pull(self):
        docker = Docker()
        docker.present.update(images.plan(SOURCE, runtime=docker)['images'])
        with mock.patch.object(images, 'Runtime', return_value=docker), \
             mock.patch('builtins.input', side_effect=AssertionError('unexpected approval')), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(install._acquire_images(), 'present')
        self.assertFalse(any(c[0][1] == 'pull' for c in docker.calls))

    def test_stage_before_preparation_and_cancel_retains_image_acquisition(self):
        harness = setup_tests.GuidedSetupTests()
        image_stage = mock.Mock(return_value='acquired')
        status, output, events = harness.run_setup(harness.settings_answers + ['no'],
                                                   images_callback=image_stage)
        image_stage.assert_called_once_with()
        self.assertEqual(status, 3, output)
        self.assertIn('foundation image acquisition/digest/platform readback', output)
        self.assertIn('preserved', output)
        self.assertFalse(any(e[0] == 'prepare' for e in events))
        # EOF after acquisition is also an incomplete install, not a no-op success.
        status, output, _ = harness.run_setup(harness.settings_answers, images_callback=lambda: 'acquired')
        self.assertEqual(status, 3, output)
        self.assertIn('foundation image acquisition/digest/platform readback', output)

    def test_image_refusal_or_partial_failure_never_reaches_preparation(self):
        harness = setup_tests.GuidedSetupTests()
        for result in (None, images.Error('REPLACED-private', acquired=('REPLACED-acquired',),
                                         attempted=('REPLACED-attempted',))):
            def stage():
                if isinstance(result, Exception):
                    raise result
                return result
            status, output, events = harness.run_setup(harness.settings_answers + ['prepare'],
                                                       images_callback=stage)
            self.assertFalse(any(e[0] in ('prepare', 'verify', 'start') for e in events))
            self.assertNotIn('REPLACED-private', output)
            self.assertIn('full installation incomplete', output)
            if isinstance(result, Exception):
                self.assertEqual(status, 1)
                self.assertIn('REPLACED-acquired', output)
                self.assertIn('cached', output)


if __name__ == '__main__':
    unittest.main()
