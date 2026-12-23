import { createRouter, createWebHistory } from 'vue-router'
import { useAuth } from '@/composables/useAuth'
import LoginView from '@/views/LoginView.vue'

const routes = [
  {
    path: '/vue',
    redirect: '/'
  },
  {
    path: '/dashboard',
    redirect: '/'
  },
  {
    path: '/',
    name: 'Home',
    component: () => import('@/views/CiView.vue'),
    meta: { titleKey: 'ci.title' }
  },
  {
    path: '/ci-build',
    name: 'CiBuild',
    component: () => import('@/views/CiBuildView.vue'),
    meta: { titleKey: 'ciBuild.title' }
  },
  {
    path: '/login',
    name: 'Login',
    component: LoginView,
  },
  {
    path: '/servers',
    name: 'Servers',
    component: () => import('@/views/ServersView.vue'),
    meta: { titleKey: 'sidebar.servers' }
  },
  {
    path: '/deploy/ssh',
    name: 'SshDeploy',
    component: () => import('@/views/SshDeployView.vue'),
    meta: { titleKey: 'sidebar.sshDeploy' }
  },
  {
    path: '/deploy/docker',
    name: 'DockerDeploy',
    component: () => import('@/views/DockerDeployView.vue'),
    meta: { titleKey: 'sidebar.dockerDeploy' }
  },
  {
    path: '/deploy/k8s',
    name: 'K8sDeploy',
    component: () => import('@/views/K8sDeployView.vue'),
    meta: { titleKey: 'sidebar.k8sDeploy' }
  },
  {
    path: '/shell',
    name: 'Shell',
    component: () => import('@/views/ShellView.vue'),
    meta: { titleKey: 'sidebar.webShell' }
  },
  {
    path: '/logs',
    name: 'Logs',
    component: () => import('@/views/LogsView.vue'),
    meta: { titleKey: 'sidebar.deployLogs' }
  },
  {
    path: '/approvals',
    name: 'Approvals',
    component: () => import('@/views/ApprovalsView.vue'),
    meta: { titleKey: 'approvals.title' }
  },
  {
    path: '/registry',
    name: 'Registry',
    component: () => import('@/views/RegistryView.vue'),
    meta: { titleKey: 'registry.title' }
  },
  {
    path: '/monitor/app',
    name: 'MonitorApp',
    component: () => import('@/views/MonitorAppView.vue'),
    meta: { titleKey: 'monitor.appTitle' }
  },
  {
    path: '/monitor/system',
    name: 'MonitorSystem',
    component: () => import('@/views/MonitorSystemView.vue'),
    meta: { titleKey: 'monitor.sysTitle' }
  },
  {
    path: '/bots',
    name: 'Bots',
    component: () => import('@/views/BotListView.vue'),
    meta: { titleKey: 'bots.title' }
  },
  {
    path: '/webhooks',
    name: 'Webhooks',
    component: () => import('@/views/WebhookView.vue'),
    meta: { titleKey: 'webhooks.title' }
  },
  {
    path: '/bots/create',
    name: 'BotCreate',
    component: () => import('@/views/BotCreateView.vue'),
    meta: { titleKey: 'route.botCreate', admin: true }
  },
  {
    path: '/bots/:id/edit',
    name: 'BotEdit',
    component: () => import('@/views/BotCreateView.vue'),
    meta: { titleKey: 'route.botEdit', admin: true }
  },
  {
    path: '/alerts',
    name: 'Alerts',
    component: () => import('@/views/AlertRulesView.vue'),
    meta: { titleKey: 'alerts.title' }
  },
  {
    path: '/custom-monitors',
    name: 'CustomMonitors',
    component: () => import('@/views/CustomMonitorsView.vue'),
    meta: { titleKey: 'customMonitor.title' }
  },
  {
    path: '/401',
    name: 'Unauthorized',
    component: () => import('@/views/ErrorView.vue'),
    props: { code: 401 },
    meta: { title: '401' }
  },
  {
    path: '/403',
    name: 'Forbidden',
    component: () => import('@/views/ErrorView.vue'),
    props: { code: 403 },
    meta: { title: '403' }
  },
  {
    path: '/500',
    name: 'ServerError',
    component: () => import('@/views/ErrorView.vue'),
    props: { code: 500 },
    meta: { title: '500' }
  },
  {
    path: '/503',
    name: 'ServiceUnavailable',
    component: () => import('@/views/ErrorView.vue'),
    props: { code: 503 },
    meta: { title: '503' }
  },
  {
    path: '/:pathMatch(.*)*',
    name: 'NotFound',
    component: () => import('@/views/ErrorView.vue'),
    props: { code: 404 },
    meta: { title: '404' }
  },

]

const router = createRouter({
  history: createWebHistory(),
  routes
})

// 导航守卫:未登录且非公开路径时先自举一次,仍失败则跳 /401.
router.beforeEach(async (to) => {
  const { state, bootstrap } = useAuth()
  // 允许未登录访问的公开路径:登录页,错误页,首页(显示介绍页)
  const publicPaths = ['/login', '/401', '/']
  if (!state.authenticated && !publicPaths.includes(to.path)) {
    await bootstrap()
    if (!state.authenticated) return '/401'
  }
})

export default router
