import axios from 'axios'

export const SESSION_ENDED_NOTICE = 'Your session has ended. Please log in again.'

export function redirectToLogin(notice = SESSION_ENDED_NOTICE) {
  localStorage.removeItem('token')
  sessionStorage.setItem('sessionExpired', notice)
  if (window.location.pathname !== '/login') window.location.href = '/login'
}

export const api = axios.create({ baseURL: '/api' })

api.interceptors.request.use((config) => {
  const token = localStorage.getItem('token')
  if (token) config.headers.Authorization = `Token ${token}`
  return config
})

api.interceptors.response.use(
  (res) => res,
  (err) => {
    if (err.response?.status === 401 && !err.config.url.includes('/auth/')) redirectToLogin()
    return Promise.reject(err)
  },
)
