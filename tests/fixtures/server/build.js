// Proves that a build value is there, without writing it into the image.
require('fs').writeFileSync('built.json', JSON.stringify({ length: (process.env.BUILD_TOKEN || '').length }))
