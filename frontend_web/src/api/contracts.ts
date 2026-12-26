import type { components } from './schema'

type Schema = components['schemas']
export type Account = Schema['CurrentUserResponse']
export type Credentials = Schema['Credentials']
export type SignupBody = Schema['SignupRequest']
export type ProfileUpdate = Schema['ProfileUpdate']
export type PasswordChange = Schema['PasswordChange']
export type Signup = Schema['SignupResponse']
export type AuthTokens = Schema['AuthSession']
export type Trip = Schema['Trip']
export type TripCreate = Schema['TripCreate']
export type TripList = Schema['TripListResponse']
