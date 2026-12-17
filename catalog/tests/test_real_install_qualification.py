"""Non-mutating boundary tests for the real isolated public-flow driver."""
import importlib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


class QualificationBoundaryTests(unittest.TestCase):
    def driver(self):
        try:
            return importlib.import_module('catalog.tests.real_install_qualification')
        except ModuleNotFoundError:
            self.fail('isolated public-flow qualification driver missing')

    def test_vm_command_has_no_host_docker_or_host_mount_authority(self):
        driver = self.driver()
        command = driver.vm_command(7, 8, 23456)
        text = ' '.join(command)
        self.assertIn('accel=tcg',text)
        self.assertEqual('2',command[command.index('-smp')+1])
        self.assertEqual('3072',command[command.index('-m')+1])
        self.assertIn('hostfwd=tcp:127.0.0.1:23456-:22',text)
        for forbidden in ('docker.sock','/srv/','virtfs','-fsdev','tap,','accel=kvm','reboot'):
            self.assertNotIn(forbidden,text)

    def test_guest_refuses_absent_or_wrong_vm_marker(self):
        driver = self.driver()
        with TemporaryDirectory() as root:
            marker = Path(root) / 'marker'
            for value in (None, 'unowned', 'issue391-'+ 'a'*32):
                if value is not None: marker.write_text(value)
                with self.assertRaises(driver.QualificationError):
                    driver.validate_guest_marker(marker, 'issue391-'+'b'*32)
            marker.write_text('issue391-'+'b'*32)
            driver.validate_guest_marker(marker, 'issue391-'+'b'*32)

    def test_guest_provisions_hash_locked_python_dependencies(self):
        self.driver()
        guest=(Path(__file__).with_name('install_qualification_guest.py')).read_text()
        for required in ('python3-venv', '--require-hashes', '--only-binary=:all:',
                         'platform/homarr/ci-requirements.txt'):
            self.assertIn(required,guest)

    def test_checked_in_image_pins_are_used_without_mutable_tag_selection(self):
        driver = self.driver()
        self.assertRegex(driver.HOMARR_IMAGE,r'@sha256:[a-f0-9]{64}$')
        self.assertRegex(driver.ABS_IMAGE,r'@sha256:[a-f0-9]{64}$')
        self.assertIn(driver.HOMARR_IMAGE, (Path(__file__).parents[2]/'platform/homarr/compose.yaml').read_text())
        self.assertIn(driver.ABS_IMAGE, (Path(__file__).parents[1]/'bundled/projects/audiobookshelf/compose.yaml').read_text())
