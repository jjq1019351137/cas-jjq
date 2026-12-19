import { useQuery } from '@tanstack/vue-query'
import { fetchSyncTasks, fetchSyncExecutions } from '@/api/syncTasks'

export function useSyncTasksQuery() {
  return useQuery({
    queryKey: ['sync-tasks'],
    queryFn: () => fetchSyncTasks(),
    // 联动同步依赖后端 is_running；页面内也有轮询，这里做兜底刷新
    refetchInterval: 5000,
    refetchOnWindowFocus: true,
  })
}

export function useSyncExecutionsQuery(syncTaskId: number) {
  return useQuery({
    queryKey: ['sync-tasks', syncTaskId, 'executions'],
    queryFn: () => fetchSyncExecutions(syncTaskId),
    enabled: syncTaskId > 0,
  })
}
