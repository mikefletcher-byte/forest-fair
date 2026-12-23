import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import local_secret_store as vault

FIXTURE={"application_key":"FIXTURE_PUBLIC_ONLY","access_token":"FIXTURE_TOKEN_ONLY","application_secret_key":"FIXTURE_SECRET_ONLY"}


@unittest.skipUnless(os.name=="nt","DPAPI CurrentUser is Windows-only")
class WindowsVaultTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/"Secrets"
        self.store=vault.ok_store(root=self.root)

    def test_save_reload_and_restart(self):
        self.assertEqual(self.store.status(),"profile_missing")
        self.store.update(FIXTURE,validator=vault.validate_ok)
        encrypted=self.store.file.read_bytes()
        for value in FIXTURE.values():
            self.assertNotIn(value.encode(),encrypted)
        self.assertEqual(self.store.load(),FIXTURE)
        # Child process proves DPAPI survives restart; do not print plaintext.
        r=subprocess.run([sys.executable,"-B",str(Path(__file__).resolve()),"--fixture-probe",str(self.root)],capture_output=True,check=True)
        self.assertEqual(r.stdout.strip(),b"RESTART_OK")
        sid=vault.current_sid()
        for path in (self.root,self.root/"ForestFair",self.store.directory):
            vault._check_acl(path,sid,True)
        for path in (self.store.file,self.store.lockfile):
            vault._check_acl(path,sid,False)

    def test_partial_update_preserves_other_fields_and_delete_confirmation(self):
        self.store.update(FIXTURE,validator=vault.validate_ok)
        self.store.update({"access_token":"FIXTURE_NEW_TOKEN"},validator=vault.validate_ok)
        self.assertEqual(self.store.load(),{**FIXTURE,"access_token":"FIXTURE_NEW_TOKEN"})
        with self.assertRaisesRegex(vault.VaultError,"confirmation_required"):
            self.store.delete()
        self.assertEqual(self.store.status(),"stored")
        self.store.delete(confirmed=True)
        self.assertEqual(self.store.status(),"profile_missing")

    def test_damage_and_namespace_swap_fail_closed(self):
        self.store.update(FIXTURE,validator=vault.validate_ok)
        second=vault.SecretStore("ForestFair","OK","Other",root=self.root)
        second.update({"example":"FIXTURE_OTHER"})
        second.file.write_bytes(self.store.file.read_bytes())
        with self.assertRaises(vault.VaultError):
            second.load()
        damaged=self.store.file.read_bytes()
        self.store.file.write_bytes(damaged[:-7])
        self.assertNotEqual(self.store.status(),"stored")
        before=self.store.file.read_bytes()
        with self.assertRaises(vault.VaultError):
            self.store.update({"access_token":"FIXTURE_NEW"},validator=vault.validate_ok)
        self.assertEqual(self.store.file.read_bytes(),before)

    def test_profile_isolation_and_initial_incomplete_rejected(self):
        with self.assertRaises(vault.VaultError):
            self.store.update({"access_token":"FIXTURE_NEW"},validator=vault.validate_ok)
        self.assertFalse(self.store.file.exists())
        self.store.update(FIXTURE,validator=vault.validate_ok)
        other=vault.SecretStore("FixtureProject","FixtureApp","FixtureProfile",root=self.root)
        other.update({"alpha":"FIXTURE_OTHER"})
        self.assertEqual(other.load(),{"alpha":"FIXTURE_OTHER"})
        self.assertEqual(self.store.load(),FIXTURE)


class PortableVaultTests(unittest.TestCase):
    def test_linux_or_explicit_environment_remains_supported(self):
        import ok_publisher as pub
        from unittest.mock import patch
        explicit={"OK_PUBLISHER_MODE":"dry-run","OK_PUBLISHER_GROUP_ID":"123",
                  "OK_PUBLISHER_APPLICATION_KEY":"FIXTURE_PUBLIC",
                  "OK_PUBLISHER_ACCESS_TOKEN":"FIXTURE_TOKEN","OK_PUBLISHER_APPLICATION_SECRET":"FIXTURE_SECRET"}
        with patch.object(vault,"load_ok_profile",side_effect=AssertionError("vault should not load")):
            config=pub.Settings(explicit)
            config.require_credentials()
            self.assertEqual(config.credential_source,"environment")
            self.assertFalse(config.use_local_vault)

    @unittest.skipUnless(os.name=="nt","Windows auto-source")
    def test_lazy_windows_vault_no_partial_mix(self):
        import ok_publisher as pub
        from unittest.mock import patch
        with patch.object(pub.os,"environ",{}),patch.object(vault,"load_ok_profile",return_value=FIXTURE) as load:
            s=pub.Settings()
            load.assert_not_called()
            self.assertEqual(s.mode,"off")
            s.require_credentials()
            self.assertEqual(load.call_count,1)
            self.assertEqual(s.credential_source,"dpapi_current_user")
            s.require_credentials()
            self.assertEqual(load.call_count,1)
        with patch.object(pub.os,"environ",{"OK_PUBLISHER_APPLICATION_KEY":"FIXTURE_PARTIAL"}),patch.object(vault,"load_ok_profile") as load:
            with self.assertRaisesRegex(pub.OKError,"missing_configuration"):
                pub.Settings().require_credentials()
            load.assert_not_called()

    def test_namespace_rejection_and_update_selection(self):
        for label in ("../escape","CON","NUL","bad/name","bad\\name","","COM1"):
            with self.assertRaises(vault.VaultError):
                vault.namespace_name(label)
        self.assertEqual(vault.needed_update(102),("access_token",))
        self.assertEqual(vault.needed_update(101),("application_key",))
        self.assertEqual(vault.needed_update(10),())
        self.assertEqual(vault.validate_ok(FIXTURE),FIXTURE)


if __name__=="__main__":
    if len(sys.argv)==3 and sys.argv[1]=="--fixture-probe":
        assert vault.ok_store(root=Path(sys.argv[2])).load()==FIXTURE
        print("RESTART_OK")
    else:
        unittest.main()
