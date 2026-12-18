import { QueryClient } from "@tanstack/react-query";
import { ApiError } from "./client";

export function createAppQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        staleTime: 15_000,
        gcTime: 5 * 60_000,
        refetchOnWindowFocus: false,
        retry: (failureCount, error) => {
          if (error instanceof ApiError && error.status !== null && error.status < 500) {
            return false;
          }
          if (error instanceof ApiError && error.status === 503) {
            return false;
          }
          return failureCount < 1;
        },
      },
    },
  });
}
