const isDevelopment = process.env.NODE_ENV === 'development';

export const logger = {
  debug: (message: string, ...args: unknown[]) => {
    if (isDevelopment) {
      console.debug(`[${new Date().toISOString()}] [DEBUG]`, message, ...args);
    }
  },
  info: (message: string, ...args: unknown[]) =>
    console.info(`[${new Date().toISOString()}] [INFO]`, message, ...args),
  warn: (message: string, ...args: unknown[]) => {
    const serialized = args.map(arg =>
      arg instanceof Error ? { name: arg.name, message: arg.message } : arg
    );
    console.warn(`[${new Date().toISOString()}] [WARN]`, message, ...serialized);
  },
  error: (message: string, error?: unknown, ...args: unknown[]) => {
    console.error(`[${new Date().toISOString()}] [ERROR]`, message, ...args);
    if (error instanceof Error) {
      console.error(`[${new Date().toISOString()}] Error details:`, {
        name: error.name,
        message: error.message,
        stack: error.stack,
      });
    } else if (error !== undefined && error !== null) {
      console.error(`[${new Date().toISOString()}] Error details:`, error);
    }
  },
};
