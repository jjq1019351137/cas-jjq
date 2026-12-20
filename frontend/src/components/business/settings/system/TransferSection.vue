<script setup lang="ts">
import { ref, reactive, watch, computed } from 'vue'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { Button } from '@/components/ui/button'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { Input } from '@/components/ui/input'
import { Save, Loader2, ArrowLeftRight, Trash2, RefreshCw, Search } from 'lucide-vue-next'
import { useToast } from '@/composables/useToast'
import { useSaveRuleConfigQuery } from '@/hooks/queries/settings'
import { patchSaveRuleConfig } from '@/api/systemSettings'
import { http } from '@/api/http'

type HistoryEntry = {
  index: number
  display_name: string
  origin_name?: string | null
  target_name?: string | null
  saved_at?: string | null
}

type HistoryGroup = {
  task_id: number
  task_uid: string
  taskname: string
  count: number
  entries: HistoryEntry[]
}

const { toast } = useToast()
const queryClient = useQueryClient()

const { data: saveRuleData, isLoading } = useSaveRuleConfigQuery()
const saving = ref(false)
const deleting = ref(false)

const form = reactive({
  skipTransferred: true,
})

watch(saveRuleData, (d) => {
  if (d) form.skipTransferred = d.enable_skip_transferred_history !== false
}, { immediate: true })

const {
  data: historyData,
  isLoading: historyLoading,
  refetch: refetchHistory,
} = useQuery({
  queryKey: ['tasks', 'transferred-history'],
  queryFn: async () => {
    const { data } = await http.get<{ items: HistoryGroup[] }>('/tasks/transferred-history')
    return data.items || []
  },
})

const searchQuery = ref('')
const selected = ref<Record<string, Set<number>>>({})
const expandedTaskId = ref<number | null>(null)

const filteredGroups = computed(() => {
  const list = historyData.value || []
  const q = searchQuery.value.trim().toLowerCase()
  if (!q) {
    return list.map((g) => ({ ...g, entries: g.entries, matchCount: g.count }))
  }
  const out: Array<HistoryGroup & { matchCount: number }> = []
  for (const g of list) {
    const taskHit = [
      g.taskname,
      String(g.task_id),
      g.task_uid,
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase()
      .includes(q)
    const entries = taskHit
      ? g.entries
      : g.entries.filter((e) => {
          const hay = [e.display_name, e.origin_name, e.target_name, e.saved_at]
            .filter(Boolean)
            .join(' ')
            .toLowerCase()
          return hay.includes(q)
        })
    if (taskHit || entries.length > 0) {
      out.push({ ...g, entries, matchCount: entries.length })
    }
  }
  return out
})

watch(searchQuery, (q) => {
  const text = String(q || '').trim()
  if (!text) return
  // 有搜索结果时自动展开第一个匹配任务，便于快速定位
  const first = filteredGroups.value[0]
  if (first) expandedTaskId.value = first.task_id
})

function keyOf(taskId: number) {
  return String(taskId)
}

function isSelected(taskId: number, index: number) {
  return selected.value[keyOf(taskId)]?.has(index) ?? false
}

function toggleEntry(taskId: number, index: number) {
  const k = keyOf(taskId)
  const next = { ...selected.value }
  const set = new Set(next[k] || [])
  if (set.has(index)) set.delete(index)
  else set.add(index)
  next[k] = set
  selected.value = next
}

function toggleAllInTask(group: HistoryGroup) {
  const k = keyOf(group.task_id)
  const next = { ...selected.value }
  const allIdx = group.entries.map((e) => e.index)
  const cur = next[k] || new Set<number>()
  if (allIdx.every((i) => cur.has(i))) {
    next[k] = new Set()
  } else {
    next[k] = new Set(allIdx)
  }
  selected.value = next
}

const selectedCount = computed(() =>
  Object.values(selected.value).reduce((n, set) => n + set.size, 0),
)

async function save() {
  saving.value = true
  try {
    await patchSaveRuleConfig({ enable_skip_transferred_history: form.skipTransferred })
    queryClient.invalidateQueries({ queryKey: ['system-settings', 'save-rules'] })
    toast.success('转存设置已保存')
  } catch (err: any) {
    toast.error(err?.response?.data?.message || '保存失败')
  } finally {
    saving.value = false
  }
}

async function deleteSelected() {
  const items = Object.entries(selected.value)
    .map(([tid, set]) => ({
      task_id: Number(tid),
      indexes: Array.from(set),
    }))
    .filter((x) => x.indexes.length > 0)
  if (!items.length) {
    toast.info('请先勾选要删除的转存记录')
    return
  }
  deleting.value = true
  try {
    await http.post('/tasks/transferred-history/delete', { items })
    selected.value = {}
    await refetchHistory()
    toast.success('已删除所选转存历史')
  } catch (err: any) {
    toast.error(err?.response?.data?.message || '删除失败')
  } finally {
    deleting.value = false
  }
}

async function clearTask(group: HistoryGroup) {
  deleting.value = true
  try {
    await http.post('/tasks/transferred-history/delete', {
      task_id: group.task_id,
      clear_all: true,
    })
    const next = { ...selected.value }
    delete next[keyOf(group.task_id)]
    selected.value = next
    await refetchHistory()
    toast.success(`已清空「${group.taskname}」转存历史`)
  } catch (err: any) {
    toast.error(err?.response?.data?.message || '清空失败')
  } finally {
    deleting.value = false
  }
}
</script>

<template>
  <div class="mx-auto max-w-3xl space-y-6">
    <SettingCard title="🔀 转存设置" description="追剧转存相关的全局行为配置" :icon="ArrowLeftRight">
      <div v-if="isLoading" class="flex items-center gap-2 text-sm text-[hsl(var(--muted-foreground))]">
        <Loader2 class="h-4 w-4 animate-spin" /> 加载中...
      </div>

      <template v-else>
        <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
          <div class="min-w-0">
            <div class="text-sm font-medium text-[hsl(var(--foreground))]">跳过已转存历史</div>
            <p class="mt-0.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
              历史只记录重命名后的剧名（如 大主宰.S01E104.mp4），再次转存按去后缀比对，同集不同后缀不重复转存。
            </p>
          </div>
          <ToggleSwitch v-model="form.skipTransferred" disabled />
        </div>
      </template>

      <template #footer>
        <Button :disabled="saving || isLoading" @click="save">
          <Loader2 v-if="saving" class="mr-2 h-4 w-4 animate-spin" />
          <Save v-else class="mr-2 h-4 w-4" />
          保存转存设置
        </Button>
      </template>
    </SettingCard>

    <SettingCard title="📋 已转存历史" description="按追剧任务查看已转存文件名，可删除一条或多条" :icon="ArrowLeftRight">
      <div class="mb-3 space-y-2">
        <div class="relative">
          <Search class="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
          <Input
            v-model="searchQuery"
            placeholder="搜索任务名 / ID / 转存文件名..."
            class="h-9 rounded-full pl-10"
          />
        </div>
        <div class="flex flex-wrap items-center justify-between gap-2">
          <p class="text-xs text-[hsl(var(--muted-foreground))]">
            <template v-if="searchQuery.trim()">
              匹配 {{ filteredGroups.length }} 个任务
            </template>
            <template v-else>
              以追剧任务为 ID；显示名为转存后的文件名。
            </template>
          </p>
          <div class="flex items-center gap-2">
            <Button size="sm" variant="outline" :disabled="historyLoading" @click="() => refetchHistory()">
              <RefreshCw class="mr-1 h-3.5 w-3.5" /> 刷新
            </Button>
            <Button
              size="sm"
              variant="destructive"
              :disabled="deleting || selectedCount === 0"
              @click="deleteSelected"
            >
              <Trash2 class="mr-1 h-3.5 w-3.5" />
              删除所选 ({{ selectedCount }})
            </Button>
          </div>
        </div>
      </div>

      <div v-if="historyLoading" class="flex items-center gap-2 text-sm text-[hsl(var(--muted-foreground))]">
        <Loader2 class="h-4 w-4 animate-spin" /> 加载历史...
      </div>
      <div v-else-if="!(historyData || []).length" class="py-8 text-center text-sm text-[hsl(var(--muted-foreground))]">
        暂无转存历史
      </div>
      <div v-else-if="!filteredGroups.length" class="py-8 text-center text-sm text-[hsl(var(--muted-foreground))]">
        未找到匹配「{{ searchQuery.trim() }}」的记录
      </div>
      <div v-else class="space-y-2">
        <div
          v-for="group in filteredGroups"
          :key="group.task_id"
          class="rounded-lg border border-[hsl(var(--border))] overflow-hidden"
        >
          <button
            type="button"
            class="flex w-full items-center justify-between gap-2 bg-[hsl(var(--muted))]/30 px-3 py-2 text-left"
            @click="expandedTaskId = expandedTaskId === group.task_id ? null : group.task_id"
          >
            <div class="min-w-0">
              <div class="truncate text-sm font-medium text-[hsl(var(--foreground))]">
                {{ group.taskname || `任务 #${group.task_id}` }}
              </div>
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
                ID {{ group.task_id }} ·
                <template v-if="searchQuery.trim()">匹配 {{ group.matchCount }} / {{ group.count }} 条</template>
                <template v-else>{{ group.count }} 条</template>
              </div>
            </div>
            <div class="flex items-center gap-2" @click.stop>
              <Button size="sm" variant="ghost" class="h-7 text-xs" @click="toggleAllInTask(group)">
                全选
              </Button>
              <Button size="sm" variant="ghost" class="h-7 text-xs text-[hsl(var(--destructive))]" :disabled="deleting" @click="clearTask(group)">
                清空
              </Button>
            </div>
          </button>
          <div v-if="expandedTaskId === group.task_id" class="max-h-64 overflow-y-auto divide-y divide-[hsl(var(--border))]">
            <label
              v-for="entry in group.entries"
              :key="`${group.task_id}-${entry.index}`"
              class="flex cursor-pointer items-start gap-2 px-3 py-2 text-sm hover:bg-[hsl(var(--muted))]/20"
            >
              <input
                type="checkbox"
                class="mt-1 h-4 w-4 rounded border-[hsl(var(--border))]"
                :checked="isSelected(group.task_id, entry.index)"
                @change="toggleEntry(group.task_id, entry.index)"
              />
              <span class="min-w-0 flex-1">
                <span class="block truncate font-medium text-[hsl(var(--foreground))]">{{ entry.display_name }}</span>
                <span v-if="entry.origin_name && entry.origin_name !== entry.display_name" class="block truncate text-[11px] text-[hsl(var(--muted-foreground))]">
                  原名：{{ entry.origin_name }}
                </span>
                <span v-if="entry.saved_at" class="block text-[11px] text-[hsl(var(--muted-foreground))]">{{ entry.saved_at }}</span>
              </span>
            </label>
          </div>
        </div>
      </div>
    </SettingCard>
  </div>
</template>
