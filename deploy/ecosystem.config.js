// pm2 process file for the reels-kg dashboard + /wmv content studio.
//   pm2 start deploy/ecosystem.config.js && pm2 save
//   pm2 restart reels-kg      (after a git pull)
module.exports = {
  apps: [
    {
      name: 'reels-kg',
      cwd: '/opt/reels-kg',
      script: '/opt/reels-kg/deploy/start-wmv.sh',
      interpreter: 'bash',
      instances: 1,            // one process: the job worker and login rate limiter are in-memory
      exec_mode: 'fork',
      autorestart: true,
      max_restarts: 10,
      restart_delay: 3000,
      kill_timeout: 10000,     // let the job worker finish its current stage on stop
      max_memory_restart: '1G',
      time: true,
      out_file: '/opt/reels-kg/logs/reels-kg.out.log',
      error_file: '/opt/reels-kg/logs/reels-kg.err.log',
      merge_logs: true,
    },
  ],
};
