import unittest
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"backend"))
from unittest.mock import patch
import httpx
from app.services import model_catalog as catalog

class ModelCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_reasoning_levels_are_display_only(self):
        row={'value':'opus','supportedEffortLevels':['low','high'],'default_reasoning_level':'high'}
        self.assertEqual(catalog.options(row),{'levels':[{'id':'low','label':'low'},{'id':'high','label':'high'}],'default':'high'})

    async def test_unknown_engine_has_no_catalog(self):
        for engine in ('codex', 'dsh', 'claude', 'deepseek', 'custom'):
            with self.assertRaises(catalog.CatalogError):
                await catalog.discover(engine)

    async def test_google_catalog_delegates_to_primary_provider(self):
        from app.providers import registry
        fake = type('Fake', (), {})()
        async def list_models():
            return [{'id': 'gemini-4-neon', 'label': 'Gemini 4 Neon', 'reasoning': {'levels': [{'id': 'high', 'label': 'high'}], 'default': 'high', 'source': 'api'}}]
        fake.list_models = list_models
        with patch.object(registry, '_get_primary', return_value=fake):
            models = await catalog.models('google')
        self.assertEqual(models[0]['id'], 'gemini-4-neon')
        self.assertEqual(models[0]['reasoning']['source'], 'api')

    async def test_preserves_provider_ids_labels_and_order(self):
        value={'data':[{'id':'org/model+v2@beta','name':'Custom label'},{'id':'模型/新版本','display_name':'中文模型'},{'id':'org/model+v2@beta'}]}
        self.assertEqual(catalog.parse(value),[{'id':'org/model+v2@beta','label':'Custom label'},{'id':'模型/新版本','label':'中文模型'}])

    async def test_empty_catalog_remains_empty_and_control_ids_are_rejected(self):
        self.assertEqual(catalog.parse({'data':[]}),[])
        with self.assertRaises(catalog.CatalogError): catalog.parse({'data':[{'id':'bad\nvalue'}]})

if __name__=='__main__':unittest.main()
