import unittest
from pathlib import Path
from app.main import templates


class TokenRefreshDisplayTests(unittest.TestCase):
    def test_email_cell_renders_small_refresh_time_and_legacy_placeholder(self):
        source = Path('app/templates/admin/index.html').read_text()
        cell = source.split('<td data-label="邮箱">', 1)[1].split('</td>', 1)[0]
        template = templates.env.from_string(cell)
        for stamp, expected in [(None, '未刷新'), ('2026-12-06T12:34:56', '2026-12-06 12:34')]:
            html = template.render(team={'email': 'mother@example.test', 'account_role': 'account-owner', 'last_token_refresh_at': stamp})
            self.assertIn('class="text-muted small"', html)
            self.assertIn('font-size: 11px', html)
            self.assertIn('上次刷新：' + expected, html)
            self.assertLess(html.index('mother@example.test'), html.index('上次刷新'))
        templates.env.get_template('admin/index.html')
