/*
 * Network system calls with process lineage, for the observer calibration
 * (tools/observer-calibration/run.sh). One line per event, "KIND t=... k=v":
 *
 *   EXEC / EXIT      a process image starts or ends: pid, parent pid, name
 *   SOCKET           an AF_INET (2) or AF_INET6 (30) socket is created
 *   CONNECT          connect() to an IPv4 (16-byte) or IPv6 (28-byte) address
 *   SENDTO / SENDMSG a datagram addressed to such an address
 *   CONNECTX         connectx() (destination not decoded)
 *   OTHER            connect/sendto with another address length: the family
 *   RET              the return value and errno of the call above (same tid)
 *
 * Every field comes from the kernel at the call: pid, ppid, tid and the
 * executable name, the destination copied from the caller's own arguments,
 * and the call's errno. Nothing is taken from the process's output.
 *
 * port= is the full 16-bit port; ph= and pl= are its two raw bytes (network
 * order), kept for an independent check. Calibration run 1 (420fdd3)
 * shifted the high byte as a uint8_t, which D does not widen, so its port=
 * holds only the low byte and it has no ph/pl: analyze.py treats such a
 * trace as low-byte-only (partial), never as a full port.
 * Times are walltimestamp (nanoseconds since the epoch). run.sh starts this
 * with -Z, so a probe this kernel lacks is skipped rather than fatal.
 */

#pragma D option quiet
#pragma D option switchrate=20hz
#pragma D option bufsize=16m
#pragma D option dynvarsize=8m

BEGIN
{
	printf("READY t=%d\n", walltimestamp);
}

proc:::exec-success
{
	printf("EXEC t=%d pid=%d ppid=%d name=%s\n", walltimestamp, pid, ppid, execname);
}

proc:::exit
{
	printf("EXIT t=%d pid=%d ppid=%d name=%s\n", walltimestamp, pid, ppid, execname);
}

/* --- socket() for the Internet families ----------------------------------- */

syscall::socket:entry
/arg0 == 2 || arg0 == 30/
{
	self->sk = 1;
	self->skdom = arg0;
	self->sktype = arg1;
}

syscall::socket:return
/self->sk/
{
	printf("SOCKET t=%d pid=%d ppid=%d tid=%d name=%s domain=%d type=%d ret=%d errno=%d\n",
	    walltimestamp, pid, ppid, tid, execname, self->skdom, self->sktype,
	    (int)arg0, errno);
	self->sk = 0;
}

/* --- connect() ---------------------------------------------------------------- */

syscall::connect:entry, syscall::connect_nocancel:entry
/arg1 != 0 && arg2 == 16/
{
	this->b = (uint8_t *)copyin(arg1, 16);
	printf("CONNECT t=%d pid=%d ppid=%d tid=%d name=%s fd=%d fam=%d port=%d ph=%d pl=%d addr=%d.%d.%d.%d\n",
	    walltimestamp, pid, ppid, tid, execname, (int)arg0, this->b[1],
	    ((int)this->b[2] << 8) | (int)this->b[3], this->b[2], this->b[3],
	    this->b[4], this->b[5], this->b[6], this->b[7]);
	self->cn = 1;
}

syscall::connect:entry, syscall::connect_nocancel:entry
/arg1 != 0 && arg2 == 28/
{
	this->b = (uint8_t *)copyin(arg1, 28);
	printf("CONNECT t=%d pid=%d ppid=%d tid=%d name=%s fd=%d fam=%d port=%d ph=%d pl=%d addr=%02x%02x:%02x%02x:%02x%02x:%02x%02x:%02x%02x:%02x%02x:%02x%02x:%02x%02x\n",
	    walltimestamp, pid, ppid, tid, execname, (int)arg0, this->b[1],
	    ((int)this->b[2] << 8) | (int)this->b[3], this->b[2], this->b[3],
	    this->b[8], this->b[9], this->b[10], this->b[11],
	    this->b[12], this->b[13], this->b[14], this->b[15],
	    this->b[16], this->b[17], this->b[18], this->b[19],
	    this->b[20], this->b[21], this->b[22], this->b[23]);
	self->cn = 1;
}

syscall::connect:entry, syscall::connect_nocancel:entry
/arg1 != 0 && arg2 >= 2 && arg2 != 16 && arg2 != 28/
{
	this->b = (uint8_t *)copyin(arg1, 2);
	printf("OTHER t=%d pid=%d ppid=%d tid=%d name=%s call=connect fd=%d fam=%d addrlen=%d\n",
	    walltimestamp, pid, ppid, tid, execname, (int)arg0, this->b[1], (int)arg2);
}

syscall::connect:return, syscall::connect_nocancel:return
/self->cn/
{
	printf("RET t=%d pid=%d tid=%d call=connect ret=%d errno=%d\n",
	    walltimestamp, pid, tid, (int)arg0, errno);
	self->cn = 0;
}

syscall::connectx:entry
{
	printf("CONNECTX t=%d pid=%d ppid=%d tid=%d name=%s fd=%d\n",
	    walltimestamp, pid, ppid, tid, execname, (int)arg0);
	self->cx = 1;
}

syscall::connectx:return
/self->cx/
{
	printf("RET t=%d pid=%d tid=%d call=connectx ret=%d errno=%d\n",
	    walltimestamp, pid, tid, (int)arg0, errno);
	self->cx = 0;
}

/* --- sendto() with an address ------------------------------------------------- */

syscall::sendto:entry, syscall::sendto_nocancel:entry
/arg4 != 0 && arg5 == 16/
{
	this->b = (uint8_t *)copyin(arg4, 16);
	printf("SENDTO t=%d pid=%d ppid=%d tid=%d name=%s fd=%d fam=%d port=%d ph=%d pl=%d addr=%d.%d.%d.%d bytes=%d\n",
	    walltimestamp, pid, ppid, tid, execname, (int)arg0, this->b[1],
	    ((int)this->b[2] << 8) | (int)this->b[3], this->b[2], this->b[3],
	    this->b[4], this->b[5], this->b[6], this->b[7], (int)arg2);
	self->sd = 1;
}

syscall::sendto:entry, syscall::sendto_nocancel:entry
/arg4 != 0 && arg5 == 28/
{
	this->b = (uint8_t *)copyin(arg4, 28);
	printf("SENDTO t=%d pid=%d ppid=%d tid=%d name=%s fd=%d fam=%d port=%d ph=%d pl=%d addr=%02x%02x:%02x%02x:%02x%02x:%02x%02x:%02x%02x:%02x%02x:%02x%02x:%02x%02x bytes=%d\n",
	    walltimestamp, pid, ppid, tid, execname, (int)arg0, this->b[1],
	    ((int)this->b[2] << 8) | (int)this->b[3], this->b[2], this->b[3],
	    this->b[8], this->b[9], this->b[10], this->b[11],
	    this->b[12], this->b[13], this->b[14], this->b[15],
	    this->b[16], this->b[17], this->b[18], this->b[19],
	    this->b[20], this->b[21], this->b[22], this->b[23], (int)arg2);
	self->sd = 1;
}

syscall::sendto:entry, syscall::sendto_nocancel:entry
/arg4 != 0 && arg5 >= 2 && arg5 != 16 && arg5 != 28/
{
	this->b = (uint8_t *)copyin(arg4, 2);
	printf("OTHER t=%d pid=%d ppid=%d tid=%d name=%s call=sendto fd=%d fam=%d addrlen=%d\n",
	    walltimestamp, pid, ppid, tid, execname, (int)arg0, this->b[1], (int)arg5);
}

syscall::sendto:return, syscall::sendto_nocancel:return
/self->sd/
{
	printf("RET t=%d pid=%d tid=%d call=sendto ret=%d errno=%d\n",
	    walltimestamp, pid, tid, (int)arg0, errno);
	self->sd = 0;
}

/* --- sendmsg() with an address (struct msghdr: name pointer, then length) ---- */

syscall::sendmsg:entry, syscall::sendmsg_nocancel:entry
/arg1 != 0/
{
	this->m = (uint64_t *)copyin(arg1, 16);
	self->mn = this->m[0];
	self->ml = this->m[1] & 0xffffffff;
	self->mon = 1;
}

syscall::sendmsg:entry, syscall::sendmsg_nocancel:entry
/self->mon && self->mn != 0 && self->ml == 16/
{
	this->b = (uint8_t *)copyin(self->mn, 16);
	printf("SENDMSG t=%d pid=%d ppid=%d tid=%d name=%s fd=%d fam=%d port=%d ph=%d pl=%d addr=%d.%d.%d.%d\n",
	    walltimestamp, pid, ppid, tid, execname, (int)arg0, this->b[1],
	    ((int)this->b[2] << 8) | (int)this->b[3], this->b[2], this->b[3],
	    this->b[4], this->b[5], this->b[6], this->b[7]);
	self->sm = 1;
}

syscall::sendmsg:entry, syscall::sendmsg_nocancel:entry
/self->mon && self->mn != 0 && self->ml == 28/
{
	this->b = (uint8_t *)copyin(self->mn, 28);
	printf("SENDMSG t=%d pid=%d ppid=%d tid=%d name=%s fd=%d fam=%d port=%d ph=%d pl=%d addr=%02x%02x:%02x%02x:%02x%02x:%02x%02x:%02x%02x:%02x%02x:%02x%02x:%02x%02x\n",
	    walltimestamp, pid, ppid, tid, execname, (int)arg0, this->b[1],
	    ((int)this->b[2] << 8) | (int)this->b[3], this->b[2], this->b[3],
	    this->b[8], this->b[9], this->b[10], this->b[11],
	    this->b[12], this->b[13], this->b[14], this->b[15],
	    this->b[16], this->b[17], this->b[18], this->b[19],
	    this->b[20], this->b[21], this->b[22], this->b[23]);
	self->sm = 1;
}

syscall::sendmsg:entry, syscall::sendmsg_nocancel:entry
/self->mon/
{
	self->mon = 0;
	self->mn = 0;
	self->ml = 0;
}

syscall::sendmsg:return, syscall::sendmsg_nocancel:return
/self->sm/
{
	printf("RET t=%d pid=%d tid=%d call=sendmsg ret=%d errno=%d\n",
	    walltimestamp, pid, tid, (int)arg0, errno);
	self->sm = 0;
}
