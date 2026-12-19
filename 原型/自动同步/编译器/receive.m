#import <Foundation/Foundation.h>
#include <CommonCrypto/CommonDigest.h>
#include <dirent.h>
#include <fcntl.h>
#include <mach-o/dyld.h>
#include <pwd.h>
#include <sqlite3.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <uuid/uuid.h>
#include <rules.h>

#define KEEP (90LL * 86400000)
#define INPUT_LIMIT (2 * 1024 * 1024)
static void stop_quietly(int sig) { (void)sig; _exit(0); }
static sqlite3_int64 clock_ms(void) { return clock_gettime_nsec_np(CLOCK_REALTIME)/1000000; }

static BOOL safe(NSString *path, BOOL directory, BOOL private, BOOL optional) {
    struct stat st;
    if (lstat(path.fileSystemRepresentation,&st)) return optional && errno==ENOENT;
    if (st.st_uid!=getuid() || (st.st_mode & 022)) return NO;
    if (private && (st.st_mode & 07777)!=(directory ? 0700 : 0600)) return NO;
    return directory ? S_ISDIR(st.st_mode) : S_ISREG(st.st_mode) && st.st_nlink==1 &&
           st.st_size <= (private ? 64*1024*1024 : 128*1024);
}

static BOOL testDirectory(NSString *home) {
    char tmp[PATH_MAX], real[PATH_MAX], resolved[PATH_MAX];
    size_t n=confstr(_CS_DARWIN_USER_TEMP_DIR, tmp, sizeof tmp);
    if (!n || n>sizeof tmp || !realpath(home.fileSystemRepresentation,real)) return NO;
    NSString *actual=[NSString stringWithUTF8String:real];
    for (NSString *root in @[@"/tmp/",[NSString stringWithUTF8String:tmp]]) {
        if (!realpath(root.fileSystemRepresentation,resolved)) continue;
        NSString *canonical=[[NSString stringWithUTF8String:resolved] stringByAppendingString:@"/"];
        if ([home hasPrefix:canonical] && [home isEqualToString:actual]) return YES;
        if ([home hasPrefix:root] &&
            [[canonical stringByAppendingString:[home substringFromIndex:root.length]] isEqualToString:actual]) return YES;
    }
    return NO;
}

static NSString *installation(void) {
    char path[PATH_MAX]; uint32_t size=sizeof path;
    if (_NSGetExecutablePath(path,&size)) return nil;
    NSString *exe=[NSString stringWithUTF8String:path];
    NSString *suffix=@"/skills/parallel-board/scripts/receive";
    if (![exe hasPrefix:@"/"] || ![exe hasSuffix:suffix]) return nil;
    NSString *home=[exe substringToIndex:exe.length-suffix.length];
    struct passwd *user=getpwuid(getuid());
    if (!user || !user->pw_dir) return nil;
    NSString *expected=[[NSString stringWithUTF8String:user->pw_dir] stringByAppendingString:@"/.codex"];
    if (![home isEqualToString:expected] && !testDirectory(home)) return nil;
    NSString *root=home;
    if (!safe(root,YES,NO,NO)) return nil;
    for (NSString *part in @[@"skills",@"parallel-board",@"scripts"]) {
        root=[root stringByAppendingPathComponent:part];
        if (!safe(root,YES,NO,NO)) return nil;
    }
    return safe(exe,NO,NO,NO) ? home : nil;
}

static NSString *validatedUUID(id raw) {
    if (![raw isKindOfClass:[NSString class]] || [raw length]!=36 || ![raw canBeConvertedToEncoding:NSASCIIStringEncoding]) return nil;
    uuid_t u;
    const char *c=[raw UTF8String];
    if (!c || strlen(c)!=36 || uuid_parse(c,u)!=0) return nil;
    uuid_string_t str;
    uuid_unparse_lower(u,str);
    return [NSString stringWithUTF8String:str];
}

static sqlite3_int64 uuidtime(NSString *turn) {
    if (turn.length!=36 || [turn characterAtIndex:14]!='7') return -1;
    uuid_t u; if (uuid_parse(turn.UTF8String,u)) return -1;
    sqlite3_int64 t=0;
    for (int i=0;i<6;i++) t=(t<<8) + u[i];
    return t;
}

static NSString *eventKey(NSString *thread, NSString *turn, int kind) {
    NSString *s=[NSString stringWithFormat:@"%@/%@/%@",thread,turn,kinds[kind]];
    unsigned char buf[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(s.UTF8String,(CC_LONG)[s length],buf);
    char out[65]={0}; const char *hex="0123456789abcdef";
    for (size_t i=0;i<sizeof buf;i++) {out[2*i]=hex[buf[i]>>4];out[2*i+1]=hex[buf[i]&15];}
    return [NSString stringWithUTF8String:out];
}

static int runSQL(sqlite3 *db, const char *sql, NSArray *args, NSArray **row) {
    sqlite3_stmt *stmt=NULL;
    int rc=sqlite3_prepare_v2(db,sql,-1,&stmt,NULL);
    for (int i=0;rc==SQLITE_OK && i<(int)args.count;i++) {
        id v=args[i];
        rc=[v isKindOfClass:[NSNumber class]] ? sqlite3_bind_int64(stmt,i+1,[v longLongValue]) :
            sqlite3_bind_text(stmt,i+1,[v UTF8String],-1,SQLITE_TRANSIENT);
    }
    if (rc==SQLITE_OK) rc=sqlite3_step(stmt);
    if (row && rc==SQLITE_ROW) {
        NSMutableArray *result=[NSMutableArray array];
        for (int i=0;i<sqlite3_column_count(stmt);i++) {
            if (sqlite3_column_type(stmt,i)==SQLITE_INTEGER)
                [result addObject:@(sqlite3_column_int64(stmt,i))];
            else if (sqlite3_column_type(stmt,i)==SQLITE_TEXT) {
                const char *s=(const char *)sqlite3_column_text(stmt,i);
                NSString *text=s?[NSString stringWithUTF8String:s]:nil;
                if (!text) {rc=SQLITE_MISMATCH;break;}
                [result addObject:text];
            } else {rc=SQLITE_MISMATCH;break;}
        }
        *row=result;
        if (rc==SQLITE_ROW) rc=SQLITE_DONE;
    }
    sqlite3_finalize(stmt);
    return rc==SQLITE_DONE?SQLITE_OK:rc;
}

// Defer to capture.py for recovery. Inspect only the presence of pending files.
static BOOL pending(NSString *path) {
    int fd=open(path.fileSystemRepresentation,O_RDONLY|O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC);
    if (fd<0) return errno!=ENOENT;
    struct stat st;
    if (fstat(fd,&st) || st.st_uid!=getuid() || (st.st_mode&07777)!=0700 || flock(fd,LOCK_EX|LOCK_NB)) {
        close(fd);
        return YES;
    }
    DIR *d=fdopendir(fd);
    if (!d) {close(fd);return YES;}
    BOOL found=NO; struct dirent *e;
    errno=0;
    while ((e=readdir(d))) {
        if (strcmp(e->d_name,".") && strcmp(e->d_name,"..")) {found=YES;break;}
    }
    if (errno) found=YES;
    closedir(d);
    return found;
}

static int store(sqlite3 *db, NSString *folder, NSString *thread, NSString *turn, int kind, sqlite3_int64 now) {
    const char *begin =
    "PRAGMA trusted_schema=OFF; PRAGMA secure_delete=ON; PRAGMA temp_store=MEMORY; BEGIN IMMEDIATE;"
    "CREATE TABLE IF NOT EXISTS events(event_id TEXT PRIMARY KEY,thread_id TEXT NOT NULL,turn_id TEXT NOT NULL,"
    "kind TEXT NOT NULL,at_ms INTEGER NOT NULL,summary TEXT NOT NULL,next_text TEXT NOT NULL,question TEXT NOT NULL);"
    "CREATE INDEX IF NOT EXISTS by_thread ON events(thread_id,at_ms);"
    "CREATE INDEX IF NOT EXISTS by_time ON events(at_ms);";
    int rc=sqlite3_exec(db,begin,NULL,NULL,NULL);
    if (rc) return rc;
    if (pending([folder stringByAppendingString:@"/backlog"])) return SQLITE_BUSY;
    rc=runSQL(db,"DELETE FROM events WHERE at_ms < ?",@[@(clock_ms()-KEEP)],NULL);
    if (rc) return rc;
    NSArray *last=nil;
    rc=runSQL(db,"SELECT turn_id,kind,at_ms FROM events WHERE thread_id=? ORDER BY at_ms DESC LIMIT 1",@[thread],&last);
    if (rc) return rc;
    int state=0,relation=0;
    if (last) {
        if (![last[0] isKindOfClass:[NSString class]] || ![last[1] isKindOfClass:[NSString class]] ||
            ![last[2] isKindOfClass:[NSNumber class]] || [last[2] longLongValue]>=INT64_MAX) return SQLITE_MISMATCH;
        NSString *prev=last[0];
        sqlite3_int64 previous=[last[2] longLongValue];
        for (int i=1;i<=4;i++) if ([last[1] isEqualToString:kinds[i]]) state=i;
        if (!state) return SQLITE_MISMATCH;
        BOOL bothV7=uuidtime(prev)>=0 && uuidtime(turn)>=0;
        if ([turn isEqualToString:prev]) relation=1;
        else if (bothV7 ? strcmp(turn.UTF8String,prev.UTF8String)<0 : now<previous) relation=2;
        else {
            NSArray *seen=nil;
            rc=runSQL(db,"SELECT 1 FROM events WHERE thread_id=? AND turn_id=? LIMIT 1",@[thread,turn],&seen);
            if (rc) return rc;
            if (seen) relation=3;
        }
        now=MAX(now,previous+1);
    }
    if (transitions[(relation*5 + state)*4 + kind - 1]=='1') {
        rc=runSQL(db,"INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?,?)",
                  @[eventKey(thread,turn,kind),thread,turn,kinds[kind],@(now),labels[kind],steps[kind],questions[kind]],NULL);
        if (rc) return rc;
    }
    rc=runSQL(db,"DELETE FROM events WHERE rowid IN (SELECT rowid FROM events ORDER BY at_ms DESC,rowid DESC LIMIT -1 OFFSET 10000)",@[],NULL);
    if (rc) return rc;
    return sqlite3_exec(db,"COMMIT",NULL,NULL,NULL);
}

// Only the three identifiers cross the fallback pipe. User text never enters argv.
static void recover(NSString *home, NSString *thread, NSString *turn, int kind) {
    if (![turn isKindOfClass:[NSString class]] || !turn.length || turn.length>256) return;
    NSString *script=[home stringByAppendingString:@"/skills/parallel-board/scripts/capture.py"];
    if (!safe(script,NO,NO,NO)) return;
    NSData *raw=[NSJSONSerialization dataWithJSONObject:@{@"session_id":thread,@"turn_id":turn,@"hook_event_name":names[kind]} options:0 error:NULL];
    if (!raw || raw.length>4096) return;
    int p[2]; if (pipe(p)) return;
    if (write(p[1],raw.bytes,raw.length)!=(ssize_t)raw.length) return;
    close(p[1]);
    if (dup2(p[0],STDIN_FILENO)<0) return;
    close(p[0]);
    struct itimerval timer={0}; setitimer(ITIMER_REAL,&timer,NULL);
    execl("/usr/bin/python3","/usr/bin/python3","-I","-S","-B",script.fileSystemRepresentation,(char *)NULL);
}

static int expired(void *deadline) {
    return clock_gettime_nsec_np(CLOCK_MONOTONIC)>=*(uint64_t *)deadline;
}

static void capture(void) {
    NSString *home=installation();
    if (!home) return;
    NSMutableData *raw=[NSMutableData data];
    char buf[16384]; ssize_t n;
    while ((n=read(0,buf,sizeof buf))>0) {
        if (raw.length+n>INPUT_LIMIT) return;
        [raw appendBytes:buf length:n];
    }
    if (n<0) return;
    NSDictionary *input=[NSJSONSerialization JSONObjectWithData:raw options:0 error:NULL];
    if (![input isKindOfClass:[NSDictionary class]]) return;
    for (NSString *key in @[@"agent_id",@"agent_type"]) if (input[key] && input[key]!=[NSNull null]) return;
    if (![input[@"hook_event_name"] isKindOfClass:[NSString class]]) return;
    int kind=0;
    for (int i=1;i<=4;i++) if ([input[@"hook_event_name"] isEqualToString:names[i]]) kind=i;
    if (!kind || kind==3) return; // Stop is registered to capture.py directly.
    NSString *thread=validatedUUID(input[@"session_id"]);
    if (!thread) return;
    NSString *turn=validatedUUID(input[@"turn_id"]);
    if (!turn) {recover(home,thread,input[@"turn_id"],kind);return;}
    sqlite3_int64 t=uuidtime(turn),now=clock_ms();
    if (t>=0 && (t<now-KEEP || t>now+86400000)) return;

    NSString *folder=[home stringByAppendingString:@"/parallel-board"];
    if (mkdir(folder.fileSystemRepresentation,0700) && errno!=EEXIST) return;
    if (!safe(folder,YES,YES,NO)) return;
    NSString *dbpath=[folder stringByAppendingString:@"/progress.sqlite3"];
    for (NSString *s in @[@"",@"-journal",@"-wal",@"-shm"]) if (!safe([dbpath stringByAppendingString:s],NO,YES,YES)) return;
    sqlite3 *db=NULL;
    int rc=sqlite3_open_v2(dbpath.fileSystemRepresentation,&db,SQLITE_OPEN_READWRITE|SQLITE_OPEN_CREATE|SQLITE_OPEN_NOFOLLOW,NULL);
    if (rc==SQLITE_OK) {
        uint64_t deadline=clock_gettime_nsec_np(CLOCK_MONOTONIC)+250000000;
        sqlite3_progress_handler(db,5000,expired,&deadline);
        sqlite3_busy_timeout(db,35);
        rc=store(db,folder,thread,turn,kind,now);
        sqlite3_progress_handler(db,0,NULL,NULL);
    }
    sqlite3_close(db);
    if (rc!=SQLITE_OK) recover(home,thread,turn,kind);
}

int main(void) {
    umask(077);
    int sink=open("/dev/null",O_WRONLY);
    if (sink>=0) {dup2(sink,1);dup2(sink,2);if (sink>2) close(sink);}
    signal(SIGALRM,stop_quietly);
    struct itimerval timer={{0,0},{0,750000}}; setitimer(ITIMER_REAL,&timer,NULL);
    @autoreleasepool { @try {capture();} @catch (NSException *e) { (void)e; } }
    return 0;
}
