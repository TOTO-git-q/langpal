const path = require('path');

module.exports = async context => {
  const { rcedit } = await import('rcedit');
  await rcedit(path.join(context.appOutDir, 'LangPal.exe'), {
    icon: path.join(__dirname, 'LangPal.ico'),
    'file-version': '1.0.0',
    'product-version': '1.0.0',
    'version-string': {
      ProductName: 'LangPal',
      FileDescription: 'LangPal 语伴',
      CompanyName: 'LangPal',
      OriginalFilename: 'LangPal.exe',
    },
  });
};
