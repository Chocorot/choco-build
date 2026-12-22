const built = require('./built.json')
const ms = require('ms')
require('http').createServer((_req, res) => {
  res.end(JSON.stringify({ built, ms: ms('1s'), leaked: 'BUILD_TOKEN' in process.env }))
}).listen(process.env.PORT || 3000)
